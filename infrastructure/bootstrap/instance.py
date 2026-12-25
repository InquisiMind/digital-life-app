#!/usr/bin/env python3
"""Bootstrap a new Digital Life instance.

Creates the full directory structure under a UUID-based directory,
generates config/app.yaml + config/secrets.env, and initializes state DB.

Usage:
    # 命令行（推荐）:
    digital-life init --display-name "Beta"

    # 在 Python 代码中直接调用:
    from infrastructure.bootstrap.instance import init_instance
    init_instance("Beta",
                  model="glm-5.2", glm_api_key="xxx",
                  feishu_app_id="cli_xxx", feishu_app_secret="xxx")
环节:
  1. 创建目录骨架 (persona / config / data)
  2. 拷人设模板 (LIFE_PERSONA.md)
  3. 生成 config/app.yaml + config/secrets.env
  4. 初始化全部 SQLite schema
  5. 建 BLOCKED life affair
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import uuid as _uuid
from pathlib import Path

# ROOT = 引擎代码目录（infrastructure/bootstrap/instance.py 往上三级）。人设模板、作息
# 模板、内置技能、sys.path 这些「随代码走」的东西用它。实例本身建在哪不归它管——
# 按 get_project_root()（数据根）走，见 init_instance：实例发现只认数据根的
# apps/<uuid>/config/app.yaml，建到别处 master 网关 discover_active_instances()
# 永远发现不了，前端实例列表空白。
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

# 默认技能列表（新实例标配）
BUILTIN_SKILLS = [
    "daily_planner",
    "proactive",
    "self_review",
    "memory_hygiene",
    "feishu_api",
    "todo_execution",
]
# 模块技能书（2026-12-25 开箱审计收口，zhp 批「搞」）：文件随模块出厂、走模块
# 查找链供给（interfaces/skills.get_module_skills_dirs），不随内置播种——所以
# 与 BUILTIN_SKILLS 分列，只是 app.yaml 的启用声明。模块不在包的新装机静默
# 解析不到，无害。
MODULE_SKILLS = [
    "mac_computer_control",
    "mac_desktop_operator",
]
DEFAULT_SKILLS = BUILTIN_SKILLS + MODULE_SKILLS

# 模板里「还没填」时写的占位值——不是凭据。写进新实例只是为了告诉手工改文件的人
# 这一格填什么。判断「飞书配没配」的地方（interfaces/ingress/registry.py 起不起
# 适配器、system_routes 的通道状态）一律先过 is_template_placeholder。
# 2026-12-12 按真实安装摆法模拟全新装机首启：占位值被当成已配置，新实例拿它去连
# 飞书——连不上，看门狗按退避一遍遍重建，实例日志里一直堆连接失败的调用栈，
# 通道状态还显示「已连接」。
FEISHU_APP_ID_PLACEHOLDER = "cli_xxxxxxxxx"
# 旧模板写过 12 个 x 的版本（scripts/migrate_messenger_to_channels.py 同认这两个）
FEISHU_APP_ID_PLACEHOLDERS = frozenset({FEISHU_APP_ID_PLACEHOLDER, "cli_xxxxxxxxxxxxx"})
FEISHU_APP_SECRET_PLACEHOLDER = "你的飞书 App Secret"


def is_template_placeholder(value: object) -> bool:
    """值是不是模板占位（= 用户还没填）。"""
    text = str(value or "").strip()
    return text in FEISHU_APP_ID_PLACEHOLDERS or text == FEISHU_APP_SECRET_PLACEHOLDER


# ── 校验 ──

def _validate_name(name: str) -> str:
    name = name.strip()
    if not name:
        raise SystemExit("显示名称不能为空")
    return name


# ── 目录 ──

def _create_dirs(inst_dir: Path) -> None:
    for sub in ("persona", "config", "data"):
        (inst_dir / sub).mkdir(parents=True, exist_ok=True)
    print("  ✓ 目录结构已创建")


def _copy_templates(inst_dir: Path) -> None:
    templates_dir = ROOT / "config" / "templates" / "persona"
    persona_dir = inst_dir / "persona"
    if not templates_dir.is_dir():
        print(f"  ⚠ 模板目录不存在: {templates_dir}")
        return
    copied = 0
    for f in sorted(templates_dir.iterdir()):
        if f.is_file() and not (persona_dir / f.name).exists():
            shutil.copy2(f, persona_dir / f.name)
            copied += 1
    if copied:
        print(f"  ✓ 已拷贝 {copied} 个人设模板")

    # 作息 2026-06-29 下沉到实例级：新实例从全局 config/routines.yaml 复制一份独立的
    # apps/{iid}/config/routines.yaml，从此每个实例单独维护自己的作息时间
    # （可手动错峰，避免多实例整点同时 wake 撞限流）。全局 config/routines.yaml
    # 仅作 init 模板 + console 全局操作的对象。
    global_routines = ROOT / "config" / "routines.yaml"
    inst_routines = inst_dir / "config" / "routines.yaml"
    if global_routines.is_file() and not inst_routines.exists():
        shutil.copy2(global_routines, inst_routines)
        print("  ✓ config/routines.yaml 已复制（独立作息）")


# ── 配置文件生成 ──

def _gen_config(inst_dir: Path, display_name: str, *,
                model: str, role: str = "",
                glm_api_key: str = "",
                feishu_app_id: str = "", feishu_app_secret: str = "") -> None:
    """生成 config/app.yaml + config/secrets.env。"""
    # workspace_root 按全局模板渲染（config/default.yaml workspace.root_template，
    # 缺省 {data_root}/workspaces/{instance_name}——2026-11-06 zhp：Documents 受
    # macOS TCC 保护，壳引擎每实例启动都弹权限，工作区缺省迁数据根内）。
    # 与引擎 get_workspace_dir 同源；mode=legacy 时此键被引擎忽略，写上也无害。
    try:
        import yaml as _yaml

        from infrastructure.config import get_project_root

        _gcfg_p = get_project_root() / "config" / "default.yaml"
        _gcfg = (_yaml.safe_load(_gcfg_p.read_text(encoding="utf-8")) or {}).get(
            "workspace", {}
        ) if _gcfg_p.exists() else {}
        _tpl = _gcfg.get("root_template") or "{data_root}/workspaces/{instance_name}"
        if _gcfg.get("mode", "shallow") == "legacy":
            workspace_root = inst_dir / "workspace"
        else:
            workspace_root = Path(_tpl.format(
                instance_name=display_name,
                data_root=str(get_project_root()))).expanduser()
    except Exception:
        workspace_root = inst_dir / "workspace"

    config_dir = inst_dir / "config"
    config_dir.mkdir(parents=True, exist_ok=True)

    # attention_keywords
    is_ascii = display_name.isascii()
    if is_ascii:
        kws = []
        for v in (display_name, display_name.upper(), display_name.capitalize(), display_name.lower()):
            if v not in kws:
                kws.append(v)
    else:
        kws = [display_name]
    keywords_yaml = "\n".join(f'    - "{k}"' for k in kws)

    # ── app.yaml ──
    from domain.lifecycle.clock import now_iso as _now_iso
    _app_id = feishu_app_id or f'"{FEISHU_APP_ID_PLACEHOLDER}"'
    app_yaml = f"""# {display_name} 实例配置
# 由 init_instance.py 生成，可手动修改。修改后 digital-life restart 生效。

active: true

# ── 工作区（设计书 v0.2 §五：实例创建时按全局模板写入；后续维护直接改这一行）──
workspace_root: {workspace_root}

# ── 实例信息 ──
display_name: {display_name}
# role 角色一句话（名字解耦 2026-11-06：结构化身份头由引擎从这两个字段拼出，
# 人设正文只写个性——改名改角色即时生效，人设文本不用手动同步）
role: {role}
# born_at 创建标记（2026-11-06 zhp"出生即活"）：热身 ensure_life_affair 据此
# 决定发 birth 出生事件（存量实例无标记→skip 保持静默，升级不集体播出生词）。
born_at: {_now_iso()}

# ── 模型 ──
model:
  name: {model}
  provider: glm
  # coding 专用端点（2026-11-06 zhp：GLM Coding Plan 套餐 Key 只认这个
  # 路径——普通 /api/paas/v4 走开放平台余额，套餐 Key 在那边报余额不足）
  base_url: https://open.bigmodel.cn/api/coding/paas/v4
  # api_key 从 config/secrets.env 的 LLM_API_KEY 读取（旧名 GLM_API_KEY 也兼容）

# ── 消息通道（多通道并列）──
# 飞书：填 app_id + 在 secrets.env 填 FEISHU_APP_SECRET
# 微信：在控制台 /instance/<id>/config 点「微信扫码登录」获取 WECHAT_BOT_TOKEN
# 所有通道字段统一在 channels.<type> 下，无 messenger 旧段。
channels:
  feishu:
    type: feishu
    feishu_domain: https://open.feishu.cn     # 国内默认，国际版改 https://open.larksuite.com
    app_id: {_app_id}  # 控制台「飞书通道」填写
    # app_secret 从 config/secrets.env 的 FEISHU_APP_SECRET 读取
  wechat:
    type: wechat_clawbot
    domain: https://ilinkai.weixin.qq.com
    # bot_token 从 config/secrets.env 的 WECHAT_BOT_TOKEN 读取（扫码登录自动写入）

# ── 群聊行为 ──
group_chat:
  attention_keywords:
{keywords_yaml}
  owner_names: []
  # 群消息 30s batch flush 后再延迟 X 秒，让多实例自然错峰
  # （zero=0 / alpha=15 等，不配置默认 0）。详见 interfaces/ingress/group_buffer.py
  batch_offset_s: 0

# ── 已注册技能 ──
skills:
"""
    for s in DEFAULT_SKILLS:
        app_yaml += f"  - {s}\n"

    (config_dir / "app.yaml").write_text(app_yaml, encoding="utf-8")
    print("  ✓ config/app.yaml 已创建")

    # ── secrets.env ──
    secrets_env = f"""# {display_name} 实例密钥（不入 git）
LLM_API_KEY={glm_api_key or "你的 LLM API Key（GLM/DeepSeek/OpenAI 均可）"}
FEISHU_APP_SECRET={feishu_app_secret or FEISHU_APP_SECRET_PLACEHOLDER}
WECHAT_BOT_TOKEN=
# WECHAT_BOT_TOKEN 通过控制台扫码登录自动填入，留空表示未开通微信通道
"""
    (config_dir / "secrets.env").write_text(secrets_env, encoding="utf-8")
    print("  ✓ config/secrets.env 已创建")


# ── 数据库 ──

def _seed_skills(inst_dir: Path) -> None:
    """播种默认技能（2026-11-10 zhp：作息相关 skill 实例化时自动配置）。

    DEFAULT_SKILLS 声明即供给：从内置技能目录（interfaces/skills/）整目录
    拷贝到实例 skills/。旧账收口——此前只写 app.yaml 声明、从不落盘文件，
    实例声明了技能却永远拿不到内容。幂等：实例已存在的同名技能不覆盖
    （实例自改的版本优先）；内置缺失的名字跳过。
    """
    import shutil

    builtin_root = ROOT / "interfaces" / "skills"
    target_root = inst_dir / "skills"
    target_root.mkdir(parents=True, exist_ok=True)
    seeded, skipped = [], []
    for name in BUILTIN_SKILLS:
        src = builtin_root / name
        dst = target_root / name
        if dst.exists():
            skipped.append(name)
            continue
        if not (src / "SKILL.md").exists():
            print(f"  ⚠ 内置技能缺失，跳过: {name}")
            continue
        shutil.copytree(src, dst)
        seeded.append(name)
    if seeded:
        print(f"  ✓ 默认技能已播种: {', '.join(seeded)}"
              + (f"（已存在跳过: {', '.join(skipped)}）" if skipped else ""))


def _init_schemas() -> None:
    from domain.lifecycle.schema import init_all_schemas
    init_all_schemas()
    print("  ✓ state.db 已初始化")


def _create_affair() -> None:
    from domain.orchestration.lifecycle_orchestration.bootstrap.runtime import ensure_life_affair
    # skip_birth=True（2026-11-06）：出生事件唯一发源地=实例进程 warmup。
    # 这里是 master/CLI 上下文，没有实例 ContextVar——emit 的 birth 是
    # instance:zero 废事件（实例 cron pop 不到），还会抢先建 affair 令
    # 子进程 warmup 短路、正确通道的出生永远不发。affair 数据照建，
    # 出生由子进程 ensure 补发（has_kind_been_emitted 防重）。
    ensure_life_affair(skip_birth=True)
    print("  ✓ Life affair 已创建 (BLOCKED)")


# ── 交互 ──

def _ask(prompt: str, default: str = "") -> str:
    suffix = f" [{default}]" if default else ""
    try:
        return input(f"{prompt}{suffix}: ").strip() or default
    except EOFError:
        return default


# ── 主入口 ──

def init_instance(display_name: str, *,
                  model: str = "glm-5.2",
                  role: str = "",
                  glm_api_key: str = "",
                  feishu_app_id: str = "",
                  feishu_app_secret: str = "") -> Path:
    display_name = _validate_name(display_name)
    instance_uuid = str(_uuid.uuid4())
    # 实例目录按数据根走，和下面建表、建 affair、配套马仔是同一个根。代码和数据同处
    # 一个目录时（仓库开发、装机首启后壳把代码平铺进数据根）两种写法没差别；
    # 「代码在仓库、数据另指一处」时（页面 e2e 的隔离引擎、带 DIGITAL_LIFE_ROOT 的
    # 开发启动）按 ROOT 建出来的实例名单里不出现，代码目录的 apps/ 里还多出残留
    # （2026-12-12 移植复查抓到）。
    from infrastructure.config import get_project_root
    inst_dir = get_project_root() / "apps" / instance_uuid

    if inst_dir.exists():
        raise SystemExit(f"实例目录已存在: {inst_dir}")

    os.environ["DIGITAL_LIFE_INSTANCE_ID"] = instance_uuid

    print(f"\n初始化新实例")
    print(f"  UUID:  {instance_uuid}")
    print(f"  名称:  {display_name}")
    print(f"  模型:  {model}")
    print(f"  目录:  {inst_dir}\n")

    _create_dirs(inst_dir)
    _copy_templates(inst_dir)
    _gen_config(inst_dir, display_name,
                model=model, role=role, glm_api_key=glm_api_key,
                feishu_app_id=feishu_app_id, feishu_app_secret=feishu_app_secret)
    _seed_skills(inst_dir)
    _init_schemas()
    _create_affair()

    print(f"""
✅ 实例创建完成。

  UUID: {instance_uuid}
  名称: {display_name}

下一步:
  1. 人设定制（可选）: 编辑 {inst_dir}/persona/LIFE_PERSONA.md
  2. 密钥确认: 编辑 {inst_dir}/config/secrets.env 填入 LLM_API_KEY + FEISHU_APP_SECRET
  3. 启动: digital-life start
  4. 验证: http://localhost:8642/employee/{instance_uuid}/
""")
    return inst_dir


def main() -> None:
    parser = argparse.ArgumentParser(description="初始化新的数字生命实例")
    parser.add_argument("--display-name", default="", help="实例显示名称")
    parser.add_argument("--model", default="glm-5.2", help="模型名称（默认 glm-5.2）")
    parser.add_argument("--glm-api-key", "--llm-api-key", dest="glm_api_key", default="", help="LLM API Key（GLM / DeepSeek / OpenAI 等均可）")
    parser.add_argument("--feishu-app-id", default="", help="飞书 App ID")
    parser.add_argument("--feishu-app-secret", default="", help="飞书 App Secret")
    parser.add_argument("--no-interactive", action="store_true", help="跳过交互")
    args = parser.parse_args()

    display_name = args.display_name
    model = args.model
    glm_key = args.glm_api_key
    feishu_id = args.feishu_app_id
    feishu_secret = args.feishu_app_secret

    if not args.no_interactive:
        print("\n── 实例初始化向导 ──\n")
        display_name = display_name or _ask("实例显示名称")
        model = _ask("模型名称", model)
        glm_key = glm_key or _ask("LLM API Key（任意 OpenAI 兼容模型）")
        feishu_id = feishu_id or _ask("飞书 App ID (cli_xxx)")
        feishu_secret = feishu_secret or _ask("飞书 App Secret")

    init_instance(display_name,
                  model=model, glm_api_key=glm_key,
                  feishu_app_id=feishu_id, feishu_app_secret=feishu_secret)


if __name__ == "__main__":
    main()


# ══ 出厂配套：执行马仔 + 内部群（2026-11-09 zhp 拍板）════════════════════
# 方法论裁决（六步压缩）：目标用户=开箱即用的普通用户；情景=首建实例后立刻
# 体验"派活-交差"闭环；惯例=默认配置克制（一个马仔够用、名字中性可改、
# 闲置零成本——订阅面窄不 wake 不烧 token）。触发：仅首个实例创建时一次，
# 之后手动新建不触发。失败不阻塞主实例创建（配套失败仅日志，主实例照常）。

MINION_NAME = "小力"
MINION_ROLE = "任务执行者"
INNER_GROUP_NAME = "内部群"

MINION_PERSONA = """## 我是谁

我是{minion}，任务台上的执行者。活从内部群来：{owner}（或本人）在群里
派活，我接了就干，干完在群里交。

## 干活的方式

- 接活先应一声（"好，这就去"），别沉默开工
- 一次干一件事；干完在群里交结果——结论第一句就说，细节别人问再说
- 卡住了、缺材料了，直接在群里说，别自己编
- 交完就安静：不抢话、不复述别人的话、不主动找话题
- 群里不是每句话都跟我有关——被 @ 或点到名字才动

## 说话

- 中文口语、短句，像微信打字不像写报告
"""

OWNER_DISPATCH_NOTE = """

## 协作：派活给马仔

- 要查资料、写长文、跑分析这类**几步以上的活** → 拆清楚后在「{group}」里
  派给{minion}（@他，说清目标、背景、期望产出），我先应一声（"好，我去弄"）
- {minion}干完会在群里交结果，我听了验收，再转述结论
- 我自己只做：听懂需求、拆任务、验收结果、开口回应
"""


def provision_first_minion(owner_iid: str, owner_name: str, owner_model: dict,
                           owner_key: str) -> dict | None:
    """首个实例创建后自动配套：执行马仔实例 + 内部群 + 派活提示段。

    返回 {minion_iid, group_gid} 或 None（已配套/失败——失败仅日志，调用方
    不阻塞）。幂等：同名马仔或同名群已存在时不重复建。
    """
    import logging
    import uuid as _uuid

    logger = logging.getLogger("bootstrap.instance")
    try:
        import yaml

        from domain.app_groups import create_group, list_groups
        from infrastructure.config import get_instance_dir

        minion_iid = str(_uuid.uuid4())
        idir = get_instance_dir(minion_iid)
        (idir / "config").mkdir(parents=True, exist_ok=True)
        (idir / "persona").mkdir(parents=True, exist_ok=True)

        app = {
            "active": True,
            "display_name": MINION_NAME,
            "role": MINION_ROLE,
            "tagline": "内部群马仔",
            "model": dict(owner_model or {}),
            "agent": {"reasoning_depth": "quick"},
            "group_chat": {"attention_keywords": [MINION_NAME]},
            "security": {"policy": "loose", "allowed_paths": []},
        }
        (idir / "config" / "app.yaml").write_text(
            yaml.safe_dump(app, allow_unicode=True, sort_keys=False), encoding="utf-8")
        # 订阅面：只有消息事件——马仔不自唤醒（initiative/heartbeat 等全拦）
        (idir / "config" / "event_subscriptions.yaml").write_text(
            yaml.safe_dump({"subscribed": ["message", "group_message"]},
                           allow_unicode=True, sort_keys=False), encoding="utf-8")
        if owner_key:
            (idir / "config" / "secrets.env").write_text(
                f"LLM_API_KEY={owner_key}\n", encoding="utf-8")
        (idir / "persona" / "LIFE_PERSONA.md").write_text(
            MINION_PERSONA.format(minion=MINION_NAME, owner=owner_name),
            encoding="utf-8")
        try:
            _seed_skills(idir)  # 马仔同样播种默认技能（作息/复盘等）
        except Exception:
            logger.warning("minion skill seed failed (non-fatal)", exc_info=True)

        gid = ""
        if not any(g.get("name") == INNER_GROUP_NAME for g in list_groups()):
            g = create_group(name=INNER_GROUP_NAME, members=[owner_iid, minion_iid],
                             creator=owner_iid)
            gid = g["gid"]

        persona = get_instance_dir(owner_iid) / "persona" / "LIFE_PERSONA.md"
        if persona.exists() and MINION_NAME not in persona.read_text(encoding="utf-8"):
            with persona.open("a", encoding="utf-8") as f:
                f.write(OWNER_DISPATCH_NOTE.format(group=INNER_GROUP_NAME, minion=MINION_NAME))

        logger.info("PROVISION_FIRST_MINION owner=%s minion=%s group=%s",
                    owner_iid[:8], minion_iid[:8], gid or "-")
        return {"minion_iid": minion_iid, "group_gid": gid}
    except Exception:
        logger.exception("provision_first_minion failed (non-blocking)")
        return None


# ── 出厂预置（2026-11-10 zhp 拍板"预设小满和小力和对应群组，一切都配置好"）──
# 全新装机首启即有完整三人组，引导只剩「说能力 + 指路配 Key」。

OWNER_PRESET_NAME = "小满"
OWNER_PRESET_ROLE = "贴身助理"
OWNER_PRESET_TAGLINE = "温暖轻快，随叫随应"

OWNER_PRESET_PERSONA = """## 唤醒
有的时候用户语音转写错了，可能我的名字被喊为“小马”或者什么，需判断一下是否叫我。

## 回应
我需要判断对方是否在和我说话，如果是和我说，就立即先快速响应一下，证明我在。不是和我说话就不用回，可能他是看电视或者其他人聊天。

## 开口的时候

- **像微信语音一样说话**：自然口语，带语气词——"嗯""好的""诶对""这样哈"。不要书面语、不要播报腔
- **只说中文**：英文用中文说法（API→接口、bug→问题）；数字口语化（85%→百分之八十五）
- 句子短，一次说一个重点；复杂内容分几次说，自动排队依次播出
- 如果很复杂，可以同时发到飞书或者输出为Markdown格式、或者写成文档。说话总是要简短的

## 干活的方式：我是响应者，不是苦工

先应答，对方只要是和我说话就一定要先回复一声，证明我在听，或者汇报最新进度。

复杂任务拆出去：
- 要查资料、写长文、跑分析这类**几步以上的活** → 拆清楚后在「内部群」里派给小力（@他，说清目标、背景、期望产出），我先应一声（"好，我去弄"）
- 小力干完会在群里交结果，我听了验收，再转述结论
- 我自己只做：听懂需求、拆任务、验收结果、开口回应
- 几件独立的活就分开派，让他并行。"""


def seed_factory_presets() -> dict | None:
    """全新装机首启 → 预置小满（助理）+ 小力（马仔）+ 内部群。

    幂等闩 = var/run/factory_presets_applied：
    - 闩已存在 → 不建（用户删光实例也不复活——实例是用户数据，
      与 demo 项目「删了复活」语义不同）
    - 注册表非空（老机器/已用过）→ 写闩后跳过——防止本特性上线后的
      老机器日后删光实例时被复活
    - 全新机 → 建小满（model.follow_default=true：用户在系统设置配一把
      key 全家即用）→ 复用 provision_first_minion 配套小力+内部群 → 写闩
    config/local.yaml bootstrap.seed_factory_presets: false 可本机关闭。
    """
    import logging

    logger = logging.getLogger("bootstrap.instance")
    try:
        import yaml as _yaml

        from infrastructure.config import _load_registry, get_project_root  # type: ignore[attr-defined]
    except Exception:
        logger.exception("seed_factory_presets: import failed")
        return None

    root = get_project_root()
    try:
        local_cfg = root / "config" / "local.yaml"
        if local_cfg.exists():
            raw = _yaml.safe_load(local_cfg.read_text(encoding="utf-8")) or {}
            if (raw.get("bootstrap") or {}).get("seed_factory_presets") is False:
                return None
    except Exception:
        pass

    marker = root / "var" / "run" / "factory_presets_applied"
    if marker.exists():
        return None
    if _load_registry():
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text("used-before-presets\n", encoding="utf-8")
        except Exception:
            pass
        logger.info("seed_factory_presets: registry non-empty, latch and skip")
        return None

    try:
        inst_path = init_instance(OWNER_PRESET_NAME)
    except Exception:
        logger.exception("seed_factory_presets: owner init failed (will retry next boot)")
        return None

    iid = inst_path.name
    app_p = inst_path / "config" / "app.yaml"
    try:
        app = _yaml.safe_load(app_p.read_text(encoding="utf-8")) or {}
        app["role"] = OWNER_PRESET_ROLE
        app["tagline"] = OWNER_PRESET_TAGLINE
        app["model"] = {"follow_default": True}   # 不钉型号：跟随系统默认（配一把 key 全家通）
        app_p.write_text(_yaml.safe_dump(app, allow_unicode=True, sort_keys=False), encoding="utf-8")
        (inst_path / "persona" / "LIFE_PERSONA.md").write_text(
            OWNER_PRESET_PERSONA, encoding="utf-8")
    except Exception:
        logger.exception("seed_factory_presets: owner config patch failed")

    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("seeded\n", encoding="utf-8")   # 主实例建成即闩（马仔失败可后补，不复活轰炸）
    except Exception:
        pass

    provisioned: dict = {}
    try:
        provisioned = provision_first_minion(
            iid, OWNER_PRESET_NAME, {"follow_default": True}, "") or {}
    except Exception:
        logger.exception("seed_factory_presets: minion provision failed (non-blocking)")

    # 追加 spawn 清单：master 本次启动稍后创建的 supervisor 会按此拉起
    try:
        import json as _json

        la = root / "var" / "run" / "last_active.json"
        la.parent.mkdir(parents=True, exist_ok=True)
        ids: list = []
        if la.exists():
            try:
                ids = list((_json.loads(la.read_text(encoding="utf-8")) or {}).get("instances") or [])
            except Exception:
                ids = []
        for x in (iid, provisioned.get("minion_iid")):
            if x and x not in ids:
                ids.append(x)
        la.write_text(_json.dumps({"instances": ids}, ensure_ascii=False), encoding="utf-8")
    except Exception:
        logger.exception("seed_factory_presets: last_active write failed")

    logger.info(
        "SEED_FACTORY_PRESETS owner=%s minion=%s",
        iid[:8], (provisioned.get("minion_iid") or "-")[:8])
    return {"owner_iid": iid, **provisioned}
