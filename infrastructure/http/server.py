"""Gateway 服务器 — 协调所有核心服务。

两种运行模式：
  - run_master_gateway(): HTTP server + InstanceSupervisor，不连飞书、不跑 cron
  - run_instance_gateway(instance_id): 单个实例的 FeishuAdapter + Cron，不起 HTTP

旧函数 run_gateway() 仍保留作为兼容入口（= master 模式但不 spawn 子进程）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Optional
from datetime import timedelta

# instance_restarted 判定阈值：上个进程最后 turn 距今小于该秒数 = 执行态被重启打断。
RESTART_INTERRUPT_TURN_AGE_S = float(os.environ.get("DIGITAL_LIFE_RESTART_INTERRUPT_TURN_AGE_S", "300"))

from aiohttp import web

logger = logging.getLogger("gateway")


def _cleanup_stale_affair_on_startup(instance_id: str) -> None:
    """进程启动时清理 stale RUNNING affair。

    问题：mid-session到达的新消息事件会被 signal 到内存队列；如果进程在此之前 wake
    后 crash/重启，DB 里 affair.status=RUNNING，但内存队列丢失。

    判定语义与 cron tick 不同：这里是**进程边界**——本进程刚起,上个进程的 session
    driver 必然已死,所以无条件回退 RUNNING，不参考 turn 心跳（turn 心跳在重启瞬间可能
    还很新,但它属于已经死掉的上一个进程,不能据此认为 wake 还活着）。

    修法：立即回退 BLOCKED + 关闭 DB 中所有未关闭的 session。
    日志带上最近 turn/wake 时间,方便运维核对"这次回退是否必要"。
    """
    from domain.lifecycle.affairs.runtime import (
        get_affair, update_affair, now_iso,
    )
    from domain.lifecycle.state_machine import AffairStatus
    try:
        from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import _find_life_affair
    except Exception:
        return

    life_aid = _find_life_affair()
    if not life_aid:
        return
    aff = get_affair(life_aid)
    if not aff or aff.status != AffairStatus.RUNNING.value:
        return

    # 采集最近 turn/wake 时间仅用于日志诊断(不参与判定:重启边界必回退)。
    last_turn_at = None
    last_wake_started_at = None
    try:
        from infrastructure.persistence.instance import get_audit
        audit = get_audit(instance_id)
        last_turn_at = audit.last_turn_at()
        last_wake_started_at = audit.last_wake_started_at()
    except Exception as exc:
        logger.debug("Startup stale rollback: audit lookup failed: %s", exc)

    logger.warning(
        "Instance %s startup: found stale RUNNING affair %s (updated %s) — rolling back "
        "(process restart boundary; last_turn_at=%s last_wake_started_at=%s are ignored here "
        "because they belong to the previous, now-dead process)",
        instance_id[:8], life_aid[:8], aff.updated_at,
        last_turn_at, last_wake_started_at,
    )
    update_affair(life_aid, status=AffairStatus.BLOCKED.value, updated_at=now_iso())

    # 关闭未关闭的 sessions，避免 session_events 表残留
    try:
        import sqlite3
        from infrastructure.config import get_runtime_state_db_path
        sdb_path = get_runtime_state_db_path()
        if sdb_path.exists():
            conn = sqlite3.connect(str(sdb_path))
            conn.row_factory = sqlite3.Row
            row = conn.execute(
                "SELECT id FROM sessions WHERE ended_at IS NULL ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            conn.close()
            if row:
                from infrastructure.ai.session_db import SessionDB
                sdb = SessionDB()
                sdb.end_session(row["id"], "startup_stale_rollback")
                logger.info("Startup stale rollback closed session %s", row["id"])
    except Exception as exc:
        logger.debug("Startup stale rollback session close failed: %s", exc)

    # ── instance_restarted 事件（2026-09-10 设计，zhp 拍板「执行态重启→醒来继续」）──
    # 上个进程是执行态（RUNNING）被打断的证据 = last_turn_at 距今足够新
    # （RESTART_INTERRUPT_TURN_AGE_S，默认 300s）。新鲜的 turn 说明模型刚才还在
    # 正常产出、被外部 SIGTERM 拦腰截断——不是自己崩的，应尽快续跑。
    # 心跳陈旧（真崩溃/久跑死）不发射，走原有 stale_running_rollback 退避。
    # 事件 fire_at=now+1min 给启动流程（adapter/cron 起线程）留缓冲；
    # 到点经标准事件链路唤醒，session 15min 接续窗口自动带原对话历史。
    try:
        import time as _time
        from domain.lifecycle import clock as _clock
        if last_turn_at is not None:
            turn_age_s = _time.time() - last_turn_at
            if turn_age_s < RESTART_INTERRUPT_TURN_AGE_S:
                from domain.lifecycle.events import emit_event

                fire_at = (
                    _clock.beijing_now_dt() + timedelta(minutes=1)
                ).isoformat(timespec="seconds")
                ev_id = emit_event(
                    kind="instance_restarted",
                    payload={
                        "turn_age_s": round(turn_age_s),
                        "interrupted_at": _clock.beijing_now_iso(),
                    },
                    fire_at=fire_at,
                )
                logger.info(
                    "Instance %s emitted instance_restarted event %s "
                    "(turn_age=%.0fs < %.0fs — interrupted mid-work, will resume)",
                    instance_id[:8], ev_id, turn_age_s, RESTART_INTERRUPT_TURN_AGE_S,
                )
            else:
                logger.info(
                    "Instance %s restart: turn stale (%.0fs >= %.0fs) — no resume event, "
                    "falling back to normal retry backoff",
                    instance_id[:8], turn_age_s, RESTART_INTERRUPT_TURN_AGE_S,
                )
    except Exception as exc:
        logger.warning("instance_restarted emission failed: %s", exc)


# ──────────────────────────────── Instance 子进程模式 ────────────────────────────────


def declare_instance_wake_executor(instance_id: str) -> None:
    """实例进程的唤醒执行权声明（004 唯一执行者原则）+ 跨进程敲门钩子。

    只声明**本实例**归属。本进程 emit 给其它实例的事件（如实例在内部群 @ 另一
    实例——发消息工具逐成员投递）不就地起唤醒，而是敲门通知归属实例的执行进程：
    唤醒并发控制与接续判定是进程内存态，执行者不唯一就会出双跑者，且进程级
    状态（env、按进程缓存的路径）会跨实例串写。

    2026-11-26 实证：此前这里声明 set_wake_executor(True)（= 全部实例的执行者，
    仅 master 统一执行模式专用）——小满进程代跑小力唤醒 25 次，小力的认知与
    摘要全部写进小满的库，小力自己的进程只在被人直接触发时才执行唤醒。

    实例进程没有 supervisor：敲门经 master 的 HTTP 端点中转（infrastructure.knock）。
    """
    from domain.lifecycle.executor import register_knock_hook, set_wake_executor
    from infrastructure.knock import knock_via_master

    set_wake_executor(instance_id)
    register_knock_hook(knock_via_master)
    logger.info(
        "Instance %s wake executor scope: self-only "
        "(events emitted for other instances knock their process via master)",
        instance_id[:8],
    )


async def run_instance_gateway(instance_id: str) -> None:
    """跑单个实例：消息通道 adapter(s) + Cron loop。不起 HTTP。

    通过 registry 从 app.yaml 配置创建一个或多个通道 adapter（飞书/微信/钉钉...）。
    旧格式（只有 messenger 段）自动兼容为单飞书通道。
    """
    from application.ingress.handler import handle_message as ingress_handle_message
    from infrastructure.config import set_current_instance_id, get_project_root
    from domain.lifecycle.events import set_instance_context
    from interfaces.ingress.registry import create_adapters_from_config
    import yaml as _yaml

    # 读实例 app.yaml + secrets.env
    _root = get_project_root()
    cfg_path = _root / "apps" / instance_id / "config" / "app.yaml"
    secrets_path = _root / "apps" / instance_id / "config" / "secrets.env"
    app_yaml_cfg = {}
    if cfg_path.exists():
        try:
            app_yaml_cfg = _yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
        except Exception:
            pass
    secrets_env = {}
    if secrets_path.exists():
        for line in secrets_path.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                secrets_env[k.strip()] = v.strip().strip('"').strip("'")

    # 创建所有通道 adapter（凭证不全的通道自动跳过，不报错）
    adapters = [a for a in create_adapters_from_config(app_yaml_cfg, secrets_env) if a is not None]
    if not adapters:
        logger.info("Instance %s has no configured channels yet (all credentials empty), skipping adapter start", instance_id[:8])

    # 设置进程级 ContextVar —— 这个进程只服务于这一个实例
    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = instance_id
    try:
        set_current_instance_id(instance_id)
    except Exception:
        pass
    try:
        set_instance_context(instance_id)
    except Exception:
        pass

    # 唯一执行者声明（004 刀 1）：实例进程只执行**本实例**归属的唤醒——本进程
    # emit 的本实例事件（飞书/闹钟/巡队列）就地派发；emit 给别的实例的事件只
    # 敲门通知对方进程（对方进程的 knock_event 打断巡队列等待）。master 等触发
    # 模块进程 emit 后同样只敲门到这里的 SIGUSR2。
    declare_instance_wake_executor(instance_id)

    # 注入运行时适配器
    try:
        from application.runtime_provider import configure_runtime_provider
        configure_runtime_provider()
    except Exception as exc:
        logger.warning("configure_runtime_provider failed at instance startup: %s", exc)

    # Startup stale 清理
    try:
        _cleanup_stale_affair_on_startup(instance_id)
    except Exception as exc:
        logger.warning("Instance %s startup stale cleanup failed: %s", instance_id[:8], exc)

    # 集中初始化所有 SQLite 表
    try:
        from domain.lifecycle.schema import init_all_schemas
        init_all_schemas()
    except Exception as exc:
        # StateDbCorruptError 是 state.db 主库损坏的硬故障——继续启动会变成
        # "EMIT 全 FAILED，事件被静默吞掉"的植物人。务必 ERROR 显眼，便于发现。
        from domain.lifecycle.schema import StateDbCorruptError

        if isinstance(exc, StateDbCorruptError):
            logger.error(
                "Instance %s STATE_DB_CORRUPT — continuing start in degraded mode; "
                "EMIT writes will fail until restored from backup. Detail: %s",
                instance_id[:8],
                exc,
            )
        else:
            logger.warning("Instance %s schema init failed: %s", instance_id[:8], exc)

    # 显式触发 memory_vectors.db schema migration (V2: payload/cog_key).
    # _get_db() 是幂等的,首次访问会 ALTER TABLE; 但实例可能早已存在但长期
    # 不调召回(只写认知),导致 schema 落后。这里启动时主动跑一次,避免跨实例
    # schema 不一致(2026-07-23 review #1 真实 BUG)。
    try:
        from domain.memory.memory.recall.vector import _get_db
        vdb = _get_db()
        vdb.close()
    except Exception as exc:
        logger.debug("Instance %s memory_vectors migration probe: %s", instance_id[:8], exc)

    # ── 出生热身（004 刀 2，T011）──
    # 唤醒路径不承担一次性装载：工具注册表/向量索引/模型客户端/声纹模型
    # 在启动时全部就位。首个唤醒不再慢 2.55s（冷启动消除，FR-004）。
    import time as _wt

    _warm_t0 = _wt.time()
    try:
        # ① 工具注册表（import 副应装载全部模块，幂等缓存命中无开销）
        from interfaces.tools import ensure_loaded

        ensure_loaded()
        _warm_t1 = _wt.time()

        # ② 向量索引（memory 召回层的 embedding 模型 & 索引预加载）
        try:
            from domain.memory.memory.recall.embedding import get_embedder

            _emb = get_embedder()
            if _emb is not None:
                _emb.warmup()
        except Exception:
            pass  # 向量层不可用时静默（部分实例未配记忆层）
        _warm_t2 = _wt.time()

        # ③ 模型客户端（httpx Client 池 + provider 工厂预热）
        try:
            from infrastructure.ai.config import load_runtime_config, resolve_runtime_provider

            _rcfg = load_runtime_config()
            resolve_runtime_provider(config=_rcfg)  # 装载 provider 类（import 副应）
        except Exception:
            pass  # 实例可能未配模型，不需要预热
        _warm_t3 = _wt.time()

        # ④ 声纹模型（语音实例：71MB ONNX 首次加载 ~1s）
        try:
            from infrastructure.perception.voiceprint import _get_extractor

            _get_extractor()
        except Exception:
            pass  # 非语音实例或模型缺失时静默
        _warm_t4 = _wt.time()

        # ⑤ Life affair 自愈（2026-11-05 单机版事故：模板实例只有 schema
        # 没有 affairs 数据，_find_life_affair() 返回 None → L4 tick 每轮
        # 静默 return → 事件永远无人消费（"输入没有输出"）。ensure 幂等：
        # 已有则短路。存量实例（有 persona）skip_birth 避免突兀出生词；
        # 全新实例走默认 birth 流程。）
        try:
            from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import (
                ensure_life_affair,
            )

            # skip 判定（2026-11-06 修复 zhp"初始化事件是假的"）：旧判定用
            # "有 persona"当存量代理——被向导击穿（向导必写 persona→新实例
            # 也 skip→birth 永不入队）。改 born_at 创建标记：向导创建写入，
            # 存量实例无标记→保持 skip 静默。
            _born_at = ""
            try:
                import yaml as _yaml2

                _cfg_p = _root / "apps" / instance_id / "config" / "app.yaml"
                if _cfg_p.is_file():
                    _born_at = str(((_yaml2.safe_load(_cfg_p.read_text(encoding="utf-8")) or {}).get("born_at")) or "")
            except Exception:
                pass
            _aid = ensure_life_affair(skip_birth=not _born_at)
            logger.info(
                "Instance %s life affair ensured: %s (skip_birth=%s)",
                instance_id[:8],
                (_aid or "n/a")[:8],
                not _born_at,
            )
        except Exception as exc:
            logger.warning("Instance %s life affair ensure failed: %s", instance_id[:8], exc)

        logger.info(
            "Instance %s warmup: tools=%.2fs embed=%.2fs model=%.2fs vp=%.2fs total=%.2fs",
            instance_id[:8],
            _warm_t1 - _warm_t0, _warm_t2 - _warm_t1,
            _warm_t3 - _warm_t2, _warm_t4 - _warm_t3,
            _warm_t4 - _warm_t0,
        )
    except Exception as exc:
        logger.warning("Instance %s warmup failed (non-fatal, first wake will be cold): %s",
                       instance_id[:8], exc)

    stop_event = asyncio.Event()

    def _signal_handler(sig):
        logger.info("Instance %s received signal %s", instance_id[:8], sig)
        # 先登记停机：之后收口的后台工具按「被重启打断」回流，不当成工具失败
        # （整机停机会把工具子进程一并掐掉，见 tool_jobs 模块说明）
        try:
            from infrastructure.ai.tool_jobs import note_instance_stopping

            note_instance_stopping(instance_id)
        except Exception:
            logger.debug("note_instance_stopping failed", exc_info=True)
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler, sig)
        except NotImplementedError:
            pass

    # SIGUSR1 按键打断通道已删（2026-11-10 zhp："不需要快捷键触发了"——
    # 感知热键单守护+路由表+SIGUSR1 barge-in 全链下线；语音打断走
    # voice_ws 的 stop_tts 文本通道）。

    # SIGUSR2 = 敲门（004 刀 1）：master 等触发模块进程 emit 事件后发来
    # "尽快查看队列"通知。这里只 set knock_event 打断巡队列的等待拍——
    # 不做任何业务，唤醒决策照旧归 run_l4_tick；信号风暴由 wait+clear
    # 天然合并（敲门期间到再多信号也只提前一拍）。
    # 2026-12-21 zhp「门铃化」补一刀：同时广播到达门铃（fire_arrival），
    # 让等在「工具让路 / LLM 插队」上的等待方也即时醒——它们自己重推事实
    # （信号池 / stamp mtime），这里不掺和业务。
    knock_event = threading.Event()

    def _knock_handler():
        knock_event.set()
        try:
            from domain.lifecycle.session_events import fire_arrival

            fire_arrival(instance_id)   # 实例号取外层作用域，不靠线程上的上下文变量
        except Exception:
            pass

    # POSIX：SIGUSR2 handler（原路径原样）。Windows：SIGUSR2/add_signal_handler
    # 均不存在 → platform_compat 换 stdin-KNOCK 通道（spawn 侧往管道写行）。
    try:
        from infrastructure.platform_compat import register_knock_handler
        _channel = register_knock_handler(loop, _knock_handler)
        logger.debug("knock channel: %s", _channel)
    except (NotImplementedError, ValueError) as exc:
        logger.debug("SIGUSR2 knock handler not registered: %s", exc)

    # 启动所有通道 adapter
    started_adapters: list[Any] = []
    for adapter in adapters:
        adapter.on_message(
            lambda msg, a=adapter: ingress_handle_message(adapter=a, msg=msg)
        )
        await adapter.start()
        started_adapters.append(adapter)
        # 三态收条:把本进程的 adapter 注册到 reaction_state,
        # 这样 send_message 发送完不需要拿 adapter 引用也能撤 ⚙️
        if hasattr(adapter, "add_reaction"):
            try:
                from application.ingress.reaction_state import register_adapter
                register_adapter(adapter)
            except Exception:
                pass
        logger.info(
            "Instance %s adapter started (platform=%s, identity=%s)",
            instance_id[:8],
            getattr(adapter, "platform", "?"),
            getattr(adapter, "app_identity", "?"),
        )

    # 热加载通道：每 30s 检查一次配置/secrets 是否有变化（用户在控制台改了
    # 飞书 App ID / App Secret / 域名、微信扫码登录后，不需要重启网关即可生效）。
    # 两个维度都覆盖：1) 新平台出现  2) 同平台凭据/域名变化。
    import yaml as _yaml_reload
    from interfaces.ingress.registry import (
        channel_signatures as _channel_signatures,
        create_adapters_from_config as _caf,
    )

    def _load_reload_files() -> tuple[dict[str, Any], dict[str, str]]:
        cfg_path_r = get_project_root() / "apps" / instance_id / "config" / "app.yaml"
        secrets_path_r = get_project_root() / "apps" / instance_id / "config" / "secrets.env"
        if not cfg_path_r.exists():
            return {}, {}
        new_cfg = _yaml_reload.safe_load(cfg_path_r.read_text(encoding="utf-8")) or {}
        new_secrets: dict[str, str] = {}
        if secrets_path_r.exists():
            for line in secrets_path_r.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    new_secrets[k.strip()] = v.strip().strip('"').strip("'")
        return new_cfg, new_secrets

    # 初始签名快照（基于启动时磁盘文件）
    last_signatures = _channel_signatures(*_load_reload_files())

    async def _hot_reload_channels():
        from application.ingress.handler import handle_message as _hm
        from application.ingress.reaction_state import register_adapter
        reload_interval = 30
        while not stop_event.is_set():
            await asyncio.sleep(reload_interval)
            try:
                new_cfg, new_secrets = _load_reload_files()
                new_signatures = _channel_signatures(new_cfg, new_secrets)

                # ── 1) 找出需要重建的平台：签名变化。新平台出现也属于"签名新增"。
                platforms_to_rebuild: set[str] = set()
                for platform, sig in new_signatures.items():
                    if last_signatures.get(platform) != sig:
                        platforms_to_rebuild.add(platform)
                # ── 2) 凭据被清空/通道被移除：停止旧 adapter
                removed_platforms = {p for p in last_signatures if p not in new_signatures}
                for platform in removed_platforms:
                    platforms_to_rebuild.discard(platform)  # 单独处理：只 stop 不 start

                # 停掉被移除或凭据变化的旧 adapter
                if platforms_to_rebuild or removed_platforms:
                    stopped: list[Any] = []
                    for ad in list(started_adapters):
                        platform = getattr(ad, "platform", "")
                        if platform in platforms_to_rebuild or platform in removed_platforms:
                            try:
                                await ad.stop()
                            except Exception as exc:
                                logger.warning(
                                    "Instance %s hot-reload stop adapter %s failed: %s",
                                    instance_id[:8], platform, exc,
                                )
                            started_adapters.remove(ad)
                            stopped.append(ad)
                    if stopped:
                        logger.info(
                            "Instance %s hot-reload stopped %d adapter(s): %s",
                            instance_id[:8], len(stopped),
                            [getattr(a, "platform", "?") for a in stopped],
                        )

                # 起新 adapter（同一 platform 凭据变了或全新平台）
                # reaction_state.register_adapter 用单例覆盖；新 adapter 注册后将覆盖旧。
                if platforms_to_rebuild:
                    new_adapters = [a for a in _caf(new_cfg, new_secrets) if a is not None]
                    for new_ad in new_adapters:
                        platform = getattr(new_ad, "platform", "")
                        if platform not in platforms_to_rebuild:
                            continue
                        new_ad.on_message(
                            lambda msg, a=new_ad: _hm(adapter=a, msg=msg)
                        )
                        await new_ad.start()
                        started_adapters.append(new_ad)
                        if hasattr(new_ad, "add_reaction"):
                            try:
                                register_adapter(new_ad)
                            except Exception:
                                pass
                        logger.info(
                            "Instance %s HOT-RELOADED adapter: platform=%s identity=%s",
                            instance_id[:8],
                            platform,
                            getattr(new_ad, "app_identity", "?"),
                        )

                last_signatures.clear()
                last_signatures.update(new_signatures)
            except Exception as exc:
                logger.debug("hot reload check failed: %s", exc)

    hot_reload_task = asyncio.create_task(_hot_reload_channels())

    # 启动 Cron 循环（只 tick 当前实例）
    cron_stop = threading.Event()
    cron_thread = threading.Thread(
        target=_instance_cron_loop,
        args=(instance_id, cron_stop, knock_event),
        name=f"cron-{instance_id[:8]}",
        daemon=True,
    )
    cron_thread.start()
    logger.info("Instance %s cron loop started", instance_id[:8])

    # 启动记忆回顾 daemon（2026-12-11 zhp：回顾可以滞后——每半小时对「已安静」
    # 的 session 跑一次段回顾（叙事+复述笔记合并调用），每 session 只回顾一次。
    # 唤醒尾只做记账（record_session_digest），不再每醒一次重跑模型巩固。
    review_stop = threading.Event()
    review_thread = None
    try:
        from domain.memory.memory.summaries.consolidation_runtime import start_review_daemon

        review_thread = start_review_daemon(review_stop)
        logger.info("Instance %s memory review daemon started", instance_id[:8])
    except Exception as exc:
        logger.warning("Instance %s memory review daemon failed to start: %s", instance_id[:8], exc)

    # 启动 WAL checkpoint 循环（防 Mac 睡眠打断自动 checkpoint 导致主库损坏）
    ck_stop = threading.Event()
    ck_thread = threading.Thread(
        target=_instance_wal_checkpoint_loop,
        args=(instance_id, ck_stop),
        name=f"walck-{instance_id[:8]}",
        daemon=True,
    )
    ck_thread.start()

    # 启动社交接管 daemon（可选 — 需要 OAuth 授权后的 refresh_token）
    takeover = None
    try:
        from interfaces.social.feishu_takeover import start_takeover_daemon
        takeover = start_takeover_daemon(instance_id)
        if takeover:
            logger.info("Instance %s social takeover daemon started", instance_id[:8])
    except Exception as exc:
        logger.debug("Instance %s social takeover not started: %s", instance_id[:8], exc)

    # 感知热键已整体下线（2026-11-10 zhp："不需要快捷键触发了"）：
    # 2026-10-13 曾收敛为 master 单守护路由，现连同 worker 侧监听一并删除。

    await stop_event.wait()
    logger.info("Instance %s shutting down...", instance_id[:8])

    for adapter in adapters:
        try:
            await adapter.stop()
        except Exception:
            pass
    cron_stop.set()
    cron_thread.join(timeout=5)
    ck_stop.set()
    ck_thread.join(timeout=5)
    review_stop.set()
    if review_thread is not None:
        review_thread.join(timeout=5)
    if takeover:
        takeover.stop()
    logger.info("Instance %s stopped", instance_id[:8])


def _run_freshness_decay(instance_id: str) -> None:
    """批量跑 slice freshness decay: 读所有 chunks → update_slice_dynamics → UPDATE 回库。

    让老记忆自然衰减新鲜度, 低 fresh 的自动归档 → 从后续召回候选池中淡出。
    每 6h 跑一次 (cron loop 内调度)。
    """
    import sqlite3 as _sqlite3
    from infrastructure.config import get_runtime_memories_dir
    db_path = get_runtime_memories_dir() / "memory_vectors.db"
    if not db_path.exists():
        return
    import time as _time
    now = _time.time()
    try:
        from domain.memory.memory.recall.unified.slice import update_slice_dynamics, Slice
        conn = _sqlite3.connect(str(db_path), timeout=5.0)
        conn.row_factory = _sqlite3.Row
        # 只处理未归档的 chunk(cognition_state IS NULL or NOT IN ('archived','replaced'))
        rows = conn.execute(
            "SELECT id, source, text, created_at, phase, authority, permanence, "
            "freshness, activation, verification, evidence_count, challenge_count, "
            "cognition_state FROM chunks "
            "WHERE cognition_state IS NULL OR cognition_state NOT IN ('archived','replaced')"
        ).fetchall()
        archived = 0
        updated = 0
        for r in rows:
            s = Slice(
                id=r["id"],
                body=r["text"] or "",
                source=r["source"] or "",
                chunk_hash="",
                phase=r["phase"] or "experience",
                source_kind="",
                created_at=r["created_at"] or now,
                session_id="",
                segment_index=0,
                derived_from="[]",
                derive_kind="",
                authority=r["authority"] or 0.5,
                permanence=r["permanence"] or 0.3,
                freshness=r["freshness"] or 1.0,
                activation=r["activation"] or 0.0,
                verification=r["verification"] or 0.0,
                evidence_count=r["evidence_count"] or 0,
                challenge_count=r["challenge_count"] or 0,
                cognition_state=r["cognition_state"] or None,
                supersede_by=None,
                entity_links="[]",
                attention_tokens="[]",
                provenance="",
            )
            result = update_slice_dynamics(s, now=now)
            changes = result.get("changes", {})
            if changes:
                set_parts = []
                params_list = []
                for col, val in changes.items():
                    set_parts.append(f"{col} = ?")
                    params_list.append(val)
                set_parts.append("freshness = ?")
                params_list.append(s.freshness)
                params_list.append(r["id"])
                conn.execute(
                    f"UPDATE chunks SET {', '.join(set_parts)} WHERE id = ?",
                    params_list,
                )
                updated += 1
                if result.get("archived"):
                    archived += 1
        conn.commit()
        conn.close()
        if updated > 0:
            logger.info("freshness_decay: %d chunks updated, %d archived (instance=%s)",
                        updated, archived, instance_id[:8])
    except Exception as exc:
        logger.debug("freshness_decay inner failed: %s", exc)


def _instance_cron_loop(
    instance_id: str,
    stop_event: threading.Event,
    knock_event: "threading.Event | None" = None,
) -> None:
    """每个实例独立的 cron 循环。

    knock_event（004 刀 1）：敲门信号（SIGUSR2）set 它，等待立即被打断、
    提前进入下一轮 tick——实例事件由触发模块进程投递后经敲门直达，不必
    等满 60s 拍子；信号丢失时按原拍子巡队列兜底（推+拉双保险）。
    """
    import time
    from infrastructure.config import set_current_instance_id, reset_current_instance_id
    from domain.lifecycle.events import set_instance_context, reset_instance_context
    from infrastructure.registry_sync import sync_registries
    from infrastructure.scheduler.cron_lifecycle import run_l4_tick

    interval = int(os.environ.get("L4_CRON_INTERVAL", "60"))
    logger.info("Instance %s cron loop tick interval=%ds", instance_id[:8], interval)

    _last_decay_run = 0.0
    _DECAY_INTERVAL = 6 * 3600  # 6h 跑一次 freshness decay

    while not stop_event.is_set():
        try:
            ctx1 = set_current_instance_id(instance_id)
            ctx2 = set_instance_context(instance_id)
            try:
                # 先把工具表、事件类型表和磁盘对齐：这一拍才看得见主进程刚装的模块、刚改的模板
                sync_registries()
                run_l4_tick(instance_id=instance_id)

                # 每 6h 跑一次 slice freshness decay (让老记忆自然衰减)
                now = time.time()
                if now - _last_decay_run > _DECAY_INTERVAL:
                    try:
                        _run_freshness_decay(instance_id)
                        _last_decay_run = now
                    except Exception as exc:
                        logger.debug("freshness decay failed: %s", exc)
            finally:
                reset_instance_context(ctx2)
                reset_current_instance_id(ctx1)
        except Exception as exc:
            logger.warning("Instance %s cron tick failed: %s", instance_id[:8], exc)
        # tick 间隔内分次 sleep，便于快速响应 stop；敲门事件优先打断
        slept = 0.0
        while slept < interval and not stop_event.is_set():
            chunk = min(5.0, interval - slept)
            if knock_event is not None:
                if knock_event.wait(timeout=chunk):
                    knock_event.clear()
                    logger.info(
                        "Instance %s cron loop knocked — ticking early",
                        instance_id[:8],
                    )
                    break
            else:
                time.sleep(chunk)
            slept += chunk


def checkpoint_state_db(db_path: Path) -> tuple[int, int, int]:
    """对单个 SQLite 文件执行 PRAGMA wal_checkpoint(TRUNCATE)。

    返回 SQLite checkpoint 原生三元组 ``(busy, log_pages, checkpointed_pages)``：
    - busy != 0 表示有未结束的事务无法 checkpoint（不致命，下次再试）；
    - log_pages 归零意味着 WAL 被裁剪到 0，是健康状态。

    设计动机：Mac 频繁睡眠会让 SQLite 自动 checkpoint（默认 WAL > 1000 page 触发）
    在睡眠瞬断时写到一半 → 主库 b-tree 指针错乱（已 3 次复发）。本函数由后台
    daemon thread 周期性调用，把 WAL 在低风险时机主动清零，避免等到 4MB+ 大事务
    时被睡眠打断。IO 失败静默吞掉——别拖死 checkpoint loop。
    """
    import sqlite3

    try:
        conn = sqlite3.connect(str(db_path), timeout=5.0)
        try:
            row = conn.execute("PRAGMA wal_checkpoint(TRUNCATE);").fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.debug("wal_checkpoint skipped for %s: %s", db_path, exc)
        return (1, -1, -1)
    except OSError as exc:  # system sleep / disk transient (曾出现 disk I/O error)
        logger.debug("wal_checkpoint skipped for %s: %s", db_path, exc)
        return (1, -1, -1)

    if row is None:
        return (1, -1, -1)
    return (int(row[0]), int(row[1]), int(row[2]))


def _instance_wal_checkpoint_loop(instance_id: str, stop_event: threading.Event) -> None:
    """每个实例独立的 WAL checkpoint 循环。

    每 ``DIGITAL_LIFE_DB_CHECKPOINT_INTERVAL_S``（默认 1800s = 30min）周期性把
    state.db（以及同进程的几个 .db，如果存在）的 WAL 用 ``wal_checkpoint(TRUNCATE)``
    主动归零。沿用 cron loop 的 set/reset ContextVar 范式，让路径解析拿到正确实例。
    """
    import time
    from infrastructure.config import (
        get_instance_state_db_path,
        set_current_instance_id,
        reset_current_instance_id,
    )
    from domain.lifecycle.events import set_instance_context, reset_instance_context

    interval = int(os.environ.get("DIGITAL_LIFE_DB_CHECKPOINT_INTERVAL_S", "1800"))
    logger.info(
        "Instance %s wal_checkpoint loop interval=%ds", instance_id[:8], interval
    )

    while not stop_event.is_set():
        ctx1 = set_current_instance_id(instance_id)
        ctx2 = set_instance_context(instance_id)
        try:
            state_db = get_instance_state_db_path()
            if state_db.exists():
                busy, log_pages, cked = checkpoint_state_db(state_db)
                if busy == 0 and log_pages == 0:
                    logger.debug(
                        "Instance %s wal_checkpoint ok: checkpointed=%d pages",
                        instance_id[:8],
                        cked,
                    )
                else:
                    logger.debug(
                        "Instance %s wal_checkpoint pending: busy=%d log_pages=%d",
                        instance_id[:8],
                        busy,
                        log_pages,
                    )
        except Exception as exc:
            logger.debug(
                "Instance %s wal_checkpoint loop tick failed: %s",
                instance_id[:8],
                exc,
            )
        finally:
            reset_instance_context(ctx2)
            reset_current_instance_id(ctx1)

        # interval 内分 10s 一段 sleep，便于快速响应 stop
        slept = 0
        while slept < interval and not stop_event.is_set():
            time.sleep(min(10, interval - slept))
            slept += 10


# ──────────────────────────────── Master 主进程模式 ────────────────────────────────


async def run_master_gateway() -> None:
    """主进程：HTTP server + InstanceSupervisor。

    InstanceSupervisor 读取 var/run/last_active.json，spawn 所有子进程，
    监视并在 crash 时有限次数内重启。
    """

    # 出厂预置（2026-11-10 zhp 拍板）：全新装机首启 → 小满+小力+内部群
    # 开箱即配好，壳侧首启引导只剩能力说明+指路配 Key。幂等闩在函数内。
    try:
        from infrastructure.bootstrap.instance import seed_factory_presets
        _seeded = seed_factory_presets()
        if _seeded:
            logger.info("factory presets seeded: %s", _seeded)
    except Exception as exc:
        logger.warning("factory presets seed failed (non-fatal): %s", exc)

    # 注入运行时适配器（保险：实际 wake 在 instance 子进程里跑，子进程会
    # 自行注入。这里补一刀覆盖可能的开发模式直接跑 master 的情况，
    # 让 session_evidence 的 fallback reader 不再是 NullSessionEvidenceReader）。
    try:
        from application.runtime_provider import configure_runtime_provider
        configure_runtime_provider()
    except Exception as exc:
        logger.warning("configure_runtime_provider failed at master startup: %s", exc)

    from gateway.instance_supervisor import InstanceSupervisor

    stop_event = asyncio.Event()

    def _signal_handler(sig):
        logger.info("Master received signal %s", sig)
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler, sig)
        except NotImplementedError:
            pass

    # 启动 HTTP server
    # body 上限放宽（2026-12-06）：默认 1MB 会拒掉 24k 音色长段 TTS 的 b64
    # 推送（100 字分块 24k 采样可超 1MB）→ 整段音频 500 丢弃无声。
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app["feishu_adapters"] = []  # master 不持有 adapter

    from application.api.employee_console_routes import register
    register(app, adapter=None)

    # 系统级路由（跨实例）：/api/system/* + /employee/{iid}/assets/*
    from application.api.system_routes import add_system_routes
    add_system_routes(app)

    # 生态模块：事件网关（Bearer token 硬鉴权）+ 管理面 /api/modules/*
    try:
        from application.api.module_routes import add_module_routes
        add_module_routes(app)
    except Exception:
        logger.warning("module routes mount failed（网关不可用，基座照跑）", exc_info=True)

    # OAuth callback (飞书社交接管授权)
    try:
        from application.api.oauth_routes import register_oauth_routes
        register_oauth_routes(app)
    except Exception:
        pass

    # 广播 endpoint:接收 peer 实例的 HTTP 广播(去中心化消息总线 Phase 3)
    from application.api.broadcast_routes import add_broadcast_routes
    add_broadcast_routes(app)

    # CLI/子进程事件口子（2026-12-23 desktopctl 纯 CLI 化：截图回流等走这里）
    from application.api.internal_event_routes import add_internal_event_routes
    add_internal_event_routes(app)

    # 业务应用（服务台/配置台页面/客户 API 等）经扩展点挂载——基座只认注册
    from infrastructure import extension
    extension.mount_api(app)

    # 感知 endpoint:接收感知 daemon(独立子进程)的录屏录音理解结果
    # (feature 003-perception;spec FR-010/FR-012)。daemon 只打 master 8642。
    try:
        from application.api.perception_routes import add_perception_routes
        add_perception_routes(app)
    except Exception as exc:
        logger.warning("Perception routes failed (non-fatal): %s", exc)

    # 网页语音会话（全双工对话控制台）：页面 + WS + settings/enroll/speakers API。
    # 2026-10-30 11:25 server.py 被外部操作覆盖成旧版时此注册块丢失（当日
    # 11:09 启动的 master 还带着它）——此处按原样恢复，只增不改。
    try:
        from application.api.voice_ws_routes import add_voice_ws_routes
        add_voice_ws_routes(app)
    except Exception as exc:
        logger.warning("Voice web console routes failed (non-fatal): %s", exc)

    # Mac app shell · 实例配置写接口（persona/meta/avatar，additive 最小面）
    try:
        from application.api.app_config_routes import add_app_config_routes
        add_app_config_routes(app)
    except Exception as exc:
        logger.warning("App config routes failed (non-fatal): %s", exc)


    # 启动时同步各实例的 subscriptions.yaml(其他实例在哪群 → 各自写好 peers 列表)
    try:
        from domain.messages.broadcast import sync_subscriptions_from_registry
        sync_subscriptions_from_registry()
    except Exception as exc:
        logger.warning("sync_subscriptions failed (non-fatal): %s", exc)

    from infrastructure.http.openai_api import add_openai_routes
    add_openai_routes(app)

    port = int(os.getenv("API_SERVER_PORT") or 8642)
    runner = web.AppRunner(app)
    await runner.setup()
    bind_addr = os.getenv("API_BIND_ADDR") or "0.0.0.0"
    site = web.TCPSite(runner, bind_addr, port)
    await site.start()
    logger.info("Master HTTP server started on %s:%d", bind_addr, port)

    # 启动 supervisor
    supervisor = InstanceSupervisor()
    app["supervisor"] = supervisor  # 暴露给 HTTP routes，用于 toggle active 时联动 spawn/stop
    await supervisor.start()

    # 托管模块连接器随引擎启动（生态模块机制 G5 接线，specs/ecosystem-module-mechanism.md
    # §0.4 伴随运行）：modules.json 里 run_mode=managed 且启用的模块在这里拉起并监督；
    # 运行期的启停开关/安装/令牌轮换走 application/api/module_routes。失败不拖垮引擎。
    try:
        from infrastructure.connector_supervisor import SUPERVISOR

        SUPERVISOR.start_all(SUPERVISOR.specs_from_store())
    except Exception as exc:
        logger.warning("Connector supervisor failed to start (non-fatal): %s", exc)

    # 敲门钩子注册（004 刀 1）：master 不是唤醒执行者，emit 事件后经
    # supervisor 的信号路由向实例 worker 发 SIGUSR2，worker 的巡队列等待
    # 被打断、尽快 tick。发不通（实例未跑）时事件仍在共享队列，由 worker
    # 重启后的 tick/启动清理兜底。
    from domain.lifecycle.executor import register_knock_hook

    def _knock_instance(instance_id: str) -> bool:
        # 透传送达结果（2026-11-07 假阳性教训：丢弃返回值时 knocked=True 只表示
        # 「钩子没抛异常」，信号发给已死 Popen 也报 True——快路死了整天无人知）
        # 信号号走兼容层常量：Windows 没有 SIGUSR2（引用即 AttributeError），
        # 敲门由 supervisor 换 stdin-KNOCK 通道
        from infrastructure.platform_compat import KNOCK_SIGNUM

        return supervisor.signal_process(instance_id, KNOCK_SIGNUM)

    register_knock_hook(_knock_instance)

    # ── T013: master 统一执行躯体（004 刀 2 终态，简化版）──
    # 语音实例（或任何轻量实例）在 master 进程内直接执行唤醒：
    # · set_wake_executor(True) → _wake_or_inject 就地派发（后台线程，不阻塞 HTTP）
    # · warmup 预载工具/模型 → AIAgent 构造只差人格数据（毫秒级）
    # · supervisor 不 spawn 子进程 → 新增实例边际成本 = 配置数据（非 ~250MB 进程）
    # 触发路径不变：voice handler / perception / console 的 emit_event →
    # _wake_or_inject → 后台线程 wake_digital_life（工具已缓存）
    _master_exec = os.getenv("DL_MASTER_EXECUTION", "").strip().lower() in ("1", "true", "yes")

    if _master_exec:
        logger.info("Master unified execution mode: "
                     "instances run in this process (no per-instance spawn)")
        from domain.lifecycle.executor import set_wake_executor

        set_wake_executor(True)

        # master warmup：工具 + 模型 + 声纹（与实例进程同款 T011）
        try:
            from interfaces.tools import ensure_loaded

            ensure_loaded()
            from infrastructure.ai.config import load_runtime_config, resolve_runtime_provider

            resolve_runtime_provider(config=load_runtime_config())
            from infrastructure.perception.voiceprint import _get_extractor

            _get_extractor()
            logger.info("Master warmup complete (tools + model + voiceprint)")
        except Exception as exc:
            logger.warning("Master warmup failed (non-fatal): %s", exc)

        # 敲门钩子：master 内不需要走 SIGUSR2（自己就是执行者，
        # _wake_or_inject 在本进程内直接派发——knock 不会被调用）
        # 但保留钩子注册以防实例子进程模式共存

    # 服务调度循环（2026-09-29 服务型改造）：扫 active 服务的到期事件 →
    # 抢 DB lease → spawn 一次性 worker。服务无常驻进程，本循环是它唯一的
    # "cron"；失败不阻塞 master（无服务注册时循环空转，开销一次 stat）。
    service_loop = None
    try:
        from infrastructure.scheduler.service_runner import start_service_worker_loop

        service_loop = start_service_worker_loop()
    except Exception as exc:
        logger.warning("Service worker loop failed to start (non-fatal): %s", exc)

    # 全实例 dump 清扫守护（2026-11-17）：懒治理对停活动实例永不触发——
    # 7.3GB sessions_dumps 躺尸到磁盘满的兜底。挂 master 真实入口。
    try:
        from infrastructure.scheduler.dump_gc import start_dump_gc_daemon

        start_dump_gc_daemon()
        logger.info("Dump GC daemon started")
    except Exception as exc:
        logger.warning("Dump GC daemon failed to start: %s", exc)

    # 历史事件清扫守护（2026-12-05 zhp「清理历史事件」固化）：已消费且超
    # 保留窗（缺省 7 天）的事件逐实例删，未消费永不删。与 dump_gc 同族节奏。
    try:
        from infrastructure.scheduler.event_gc import start_event_gc_daemon

        start_event_gc_daemon()
        logger.info("Event GC daemon started")
    except Exception as exc:
        logger.warning("Event GC daemon failed to start: %s", exc)

    # 附件回收守护（2026-12-24 zhp「画面只有实时有用，没有视觉残留」）：附件
    # 账本此前只增不删（小满 18 天 487MB，99% 是她截的本机画面）。人给的不清，
    # 本机产生的按时间 + 体量回收（缺省 7 天 / 300MB）。同族节奏。
    try:
        from infrastructure.scheduler.attachment_gc import start_attachment_gc_daemon

        start_attachment_gc_daemon()
        logger.info("Attachment GC daemon started")
    except Exception as exc:
        logger.warning("Attachment GC daemon failed to start: %s", exc)

    # 日志按时间清理守护（2026-12-17 zhp「日志按时间清理即可」）：digital-life.log
    # 的保留窗此前从未生效（extMatch 与 suffix 不配），只追加的捕获日志则从不清——
    # 这里按天切、超保留窗（缺省 7 天，env LOG_RETENTION_DAYS）删。同族节奏。
    try:
        from infrastructure.scheduler.log_gc import start_log_gc_daemon

        start_log_gc_daemon()
        logger.info("Log GC daemon started")
    except Exception as exc:
        logger.warning("Log GC daemon failed to start: %s", exc)

    # 保留期清扫守护（2026-12-24 zhp 逐条定）：识别前音频留底留 2 天、话语存档
    # 未标注音频留 1 天（标注过的/被说话人标注当参考样本的永留）、运行审计
    # runtime_log.db 只留 7 天并顺带缩文件。同族节奏（6h 一扫，首扫延迟 10 分钟）。
    try:
        from infrastructure.scheduler.retention_gc import start_retention_gc_daemon

        start_retention_gc_daemon()
        logger.info("Retention GC daemon started")
    except Exception as exc:
        logger.warning("Retention GC daemon failed to start: %s", exc)

    # 话语存档成绩单守护（2026-12-17）：定时把各实例的人工标注算成一张「按声音
    # 分不分得开」的成绩单——只给人看，不改线上任何判断。有新标注才算。同族节奏。
    try:
        from infrastructure.scheduler.utterance_report import start_utterance_report_daemon

        start_utterance_report_daemon()
        logger.info("Utterance report daemon started")
    except Exception as exc:
        logger.warning("Utterance report daemon failed to start: %s", exc)

    # 感知热键单守护已删（2026-11-10 zhp："不需要快捷键触发了"）：注册块、
    # config/perception.yaml 路由表、master→worker SIGUSR1 barge-in 全链
    # 下线（见 run_instance_gateway 内 SIGUSR1 注释）。AudioSenseService 管线
    # 已随 B6 终清删除（12-06 计划；DORMANT 且被常听静默层取代）；KWS 待机
    # 唤醒另立项（audio_sense/kws.py 预留），不复活本管线。

    # restart 物理触发：POST /api/system/gateway/restart 写 var/run/.restart_requested，
    # 本 watcher 检测到后 spawn 一个独立的 `digital-life restart` 进程完成
    # stop + start —— 与 CLI `digital-life restart` 完全同语义，裸跑环境也自重启，
    # **不依赖** launchd/systemd 等外部 wrapper（历史实现只 os._exit 等外部拉起，
    # 在开发机裸跑场景下等于"直接关服务"）。
    async def _watch_restart_trigger():
        import sys
        from infrastructure.config import get_project_root

        root = get_project_root()
        trigger_path = root / "var" / "run" / ".restart_requested"
        while not stop_event.is_set():
            try:
                if trigger_path.exists():
                    try:
                        payload = trigger_path.read_text(encoding="utf-8")
                    except Exception:
                        payload = ""
                    logger.warning(
                        "Master restart triggered. Payload:\n%s\n"
                        "Delegating to a detached `digital-life restart` process "
                        "(stop old master → start new master).",
                        payload,
                    )
                    try:
                        trigger_path.unlink()
                    except OSError:
                        pass

                    # spawn 独立 session 的 restart 进程:
                    #   - start_new_session=True: 不挂靠本 master,本 master 死了它也活
                    #   - stdout/stderr → LOG_FILE:restart 输出可追溯
                    #   - detached:master graceful shutdown 不会带走它
                    # 该进程 _stop 会 SIGTERM master(配合下方 stop_event 的 graceful),
                    # 超时会 SIGKILL 兜底,sleep 2.5s 后 _start 新 master。
                    cli_path = root / "interfaces" / "cli" / "cli.py"
                    log_file = root / "var" / "logs" / "digital-life.log"
                    try:
                        log_handle = open(log_file, "a", encoding="utf-8")
                        log_handle.write(
                            "\n--- restart subprocess spawned by watcher "
                            f"at {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n"
                        )
                        log_handle.flush()
                        from infrastructure.platform_compat import spawn_kwargs
                        subprocess.Popen(
                            [sys.executable, str(cli_path), "restart",
                             "--timeout", "20", "--health-wait", "3"],
                            cwd=str(root),
                            stdout=log_handle,
                            stderr=subprocess.STDOUT,
                            **spawn_kwargs(),  # POSIX start_new_session / Windows creationflags
                            close_fds=True,
                        )
                    except Exception as spawn_exc:
                        logger.error(
                            "Failed to spawn detached restart subprocess: %s. "
                            "Master will graceful-shutdown but NOT auto-restart "
                            "(run `digital-life start` manually).",
                            spawn_exc,
                        )

                    # 触发本 master graceful shutdown(stop_event → supervisor.stop +
                    # runner.cleanup)。restart 子进程的 SIGTERM 会配合；若 graceful 卡住,
                    # 子进程 --timeout 20 会 SIGKILL 兜底。不在此 os._exit,让 graceful 走完,
                    # 避免在 graceful 还没回收实例子进程时暴死。
                    stop_event.set()
                    return
            except Exception as exc:
                logger.warning("restart watcher tick failed: %s", exc)
            await asyncio.sleep(5)

    restart_watcher_task = asyncio.create_task(_watch_restart_trigger())

    await stop_event.wait()
    logger.info("Master shutting down...")

    if service_loop:
        try:
            service_loop.stop()
        except Exception:
            pass
    # 托管模块连接器反向全停（SIGTERM → 5s 宽限 → SIGKILL）：伴随引擎运行的模块
    # 随引擎一起退出；自管模块的进程不归监督器管，不受影响
    try:
        from infrastructure.connector_supervisor import SUPERVISOR

        await asyncio.to_thread(SUPERVISOR.stop_all)
    except Exception:
        logger.warning("Connector supervisor stop failed", exc_info=True)
    await supervisor.stop()
    # 主动关语音 WS（2026-11-06 退出慢根治）：runner.cleanup() 会等所有连接
    # 的 handler 自然退出，语音 WS 卡在等客户端帧、最坏等满 aiohttp
    # shutdown_timeout（实测一次 38s）——先 close 让 finally 落库走完。
    try:
        from application.api.voice_ws_routes import shutdown_voice_ws

        await shutdown_voice_ws()
    except Exception:
        logger.debug("voice ws shutdown skipped", exc_info=True)
    await runner.cleanup()
    logger.info("Master stopped")


# ──────────────────────────────── 兼容入口 ────────────────────────────────


def _discover_feishu_bots() -> list[dict]:
    """旧版兼容：单进程扫描所有实例的 feishu bot。

    主线不再使用，保留用于回退或调试。
    """
    import yaml
    from infrastructure.config import discover_active_instances, get_project_root

    bots: dict[str, dict] = {}
    for instance_id in discover_active_instances():
        config_file = get_project_root() / "apps" / instance_id / "config" / "app.yaml"
        if not config_file.exists():
            continue
        try:
            cfg = yaml.safe_load(config_file.read_text(encoding="utf-8")) or {}
            channels = cfg.get("channels") or {}
            feishu = channels.get("feishu") or {} if isinstance(channels, dict) else {}
            app_id = (feishu.get("app_id") or "").strip() if isinstance(feishu, dict) else ""
            app_secret = ""
            secrets_path = get_project_root() / "apps" / instance_id / "config" / "secrets.env"
            if secrets_path.exists():
                for line in secrets_path.read_text(encoding="utf-8").splitlines():
                    line = line.strip()
                    if line.startswith("FEISHU_APP_SECRET="):
                        app_secret = line.split("=", 1)[1].strip().strip('"').strip("'")
                        break
            if app_id and app_id not in bots:
                bots[app_id] = {
                    "app_id": app_id,
                    "app_secret": app_secret,
                    "label": instance_id,
                }
        except Exception:
            pass

    if not bots:
        app_id = os.environ.get("FEISHU_APP_ID", "")
        app_secret = os.environ.get("FEISHU_APP_SECRET", "")
        if app_id:
            bots[app_id] = {"app_id": app_id, "app_secret": app_secret, "label": "env"}

    return list(bots.values())


async def run_gateway() -> None:
    """Legacy 单进程入口：跑 HTTP + 所有 adapter + cron。

    用于调试或单实例场景。多实例推荐用 run_master_gateway / run_instance_gateway。
    """
    adapters: list = []
    stop_event = asyncio.Event()

    # 单进程=全部模块装进同一容器（004 FR-017 双形态之一），唤醒就地执行。
    from domain.lifecycle.executor import set_wake_executor

    set_wake_executor(True)

    from interfaces.ingress.feishu import FeishuAdapter
    from application.ingress.handler import handle_message as ingress_handle_message

    for bot in _discover_feishu_bots():
        feishu = FeishuAdapter(app_id=bot["app_id"], app_secret=bot["app_secret"])
        feishu.on_message(lambda msg, f=feishu: ingress_handle_message(adapter=f, msg=msg))
        await feishu.start()
        adapters.append(feishu)
        logger.info("Feishu ingress adapter for %s started", bot["label"])

    # body 上限放宽（2026-12-06）：默认 1MB 会拒掉 24k 音色长段 TTS 的 b64
    # 推送（100 字分块 24k 采样可超 1MB）→ 整段音频 500 丢弃无声。
    app = web.Application(client_max_size=16 * 1024 * 1024)
    app["feishu_adapters"] = list(adapters)
    from application.api.employee_console_routes import register
    register(app, adapter=None)

    # 广播 endpoint:接收 peer 实例的 HTTP 广播(去中心化消息总线 Phase 3)
    from application.api.broadcast_routes import add_broadcast_routes
    add_broadcast_routes(app)

    # CLI/子进程事件口子（2026-12-23 desktopctl 纯 CLI 化：截图回流等走这里）
    from application.api.internal_event_routes import add_internal_event_routes
    add_internal_event_routes(app)


    # 启动时同步各实例的 subscriptions.yaml(其他实例在哪群 → 各自写好 peers 列表)
    try:
        from domain.messages.broadcast import sync_subscriptions_from_registry
        sync_subscriptions_from_registry()
    except Exception as exc:
        logger.warning("sync_subscriptions failed (non-fatal): %s", exc)
    from infrastructure.http.openai_api import add_openai_routes
    add_openai_routes(app)

    port = int(os.getenv("API_SERVER_PORT") or 8642)
    runner = web.AppRunner(app)
    await runner.setup()
    bind_addr = os.getenv("API_BIND_ADDR") or "0.0.0.0"
    site = web.TCPSite(runner, bind_addr, port)
    await site.start()
    logger.info("HTTP server started on %s:%d", bind_addr, port)

    cron_thread = None
    cron_stop = threading.Event()
    try:
        from infrastructure.scheduler.cron_runner import start_cron_daemon
        cron_thread = start_cron_daemon(stop_event=cron_stop)
        logger.info("Cron daemon started")
    except Exception as exc:
        logger.warning("Cron daemon failed to start: %s", exc)

    def _signal_handler(sig):
        logger.info("Received signal %s", sig)
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, _signal_handler, sig)
        except NotImplementedError:
            pass

    await stop_event.wait()
    logger.info("Gateway shutting down...")

    for adapter in adapters:
        try:
            await adapter.stop()
        except Exception:
            pass
    await runner.cleanup()
    if cron_thread and cron_thread.is_alive():
        cron_stop.set()
        cron_thread.join(timeout=5)
    logger.info("Gateway stopped")
