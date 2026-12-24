"""视觉后端统一解析器——看图（sense_image）等云视觉消费口的唯一模型来源。

2026-12-24 zhp 定案（「你肯定是要基于沿用的主力模型是啥来去决定的」）：
视觉后端不再是三个槽位各解各的（模型名/端点/Key 分头读，能拼出必然 404
的组合没人拦——实例层野键 `vision: deepseek-chat` 在 token-plan 网关上
不存在，挂了一个多月）。四情况表（2026-12-23 zhp 定形状）：

  ① 主力模型带视觉 → 整套跟主力（模型名/端点/Key 全跟），卡槽一律不看
     ——实例层 vision 野键由此自然失效；
  ② 主力不带视觉 ∧ 视觉卡配齐（模型+端点+Key 三样全有）→ 整套用卡；
  ③ 显式不跟随 → 卡（跟随开关的 UI 落地前暂并入②：卡配齐即用）；
  ④ 卡没配齐 → ok=False + 人话指路设置页，绝不发起注定 404 的请求。

「主力带不带视觉」判定 = 实例 vision_capable 声明 ∨ 型号名单兜底——与聊天
直传（vision_inline）共用同一判定，不再各算各的。
"""
from __future__ import annotations

from dataclasses import dataclass

from infrastructure.ai.config import load_runtime_config, resolve_runtime_provider
from infrastructure.ai.vision_inline import _declared_vision_capable, supports_inline_vision
from infrastructure.config import get_app_instance_id


@dataclass(frozen=True)
class VisionBackend:
    """解析结果。ok=False 时 message 是给人看的原因（调方直接透传）。"""

    ok: bool
    model: str = ""
    base_url: str = ""
    api_key: str = ""
    followed_main: bool = False  # True=整套跟主力模型
    message: str = ""


def resolve_vision_backend(instance_id: str | None = None) -> VisionBackend:
    """按四情况表解析视觉后端。读当前实例合并配置（ContextVar 路由）。"""
    cfg = load_runtime_config()
    model_cfg = cfg.get("model") if isinstance(cfg.get("model"), dict) else {}
    main = resolve_runtime_provider(config=cfg)
    main_name = str(main.get("model") or "").strip()
    main_base = str(main.get("base_url") or "").strip().rstrip("/")
    main_key = str(main.get("api_key") or "").strip()
    if not (main_name and main_base and main_key):
        missing = [label for label, v in
                   (("型号", main_name), ("端点", main_base), ("Key", main_key)) if not v]
        return VisionBackend(
            ok=False,
            message=f"主力模型链不完整（缺 {'、'.join(missing)}）——先到设置页把主模型配好，"
                    f"视觉后端跟着主力模型走。")

    iid = instance_id or get_app_instance_id() or ""
    if _declared_vision_capable(iid) or supports_inline_vision(main_name):
        # 情况①：整套跟主力。实例层 vision 野键在这里被无视（12-24 zhp：基于主力决定）
        return VisionBackend(ok=True, model=main_name, base_url=main_base,
                             api_key=main_key, followed_main=True)

    # 情况②③：主力不带视觉 → 视觉卡，必须三样配齐（不许卡模型配主力端点那种拼装）
    card_model = str((model_cfg or {}).get("vision") or "").strip()
    card_base = str((model_cfg or {}).get("vision_base_url") or "").strip().rstrip("/")
    card_key = str((model_cfg or {}).get("vision_api_key") or "").strip()
    missing = [label for label, v in
               (("模型名", card_model), ("端点", card_base), ("Key", card_key)) if not v]
    if not missing:
        return VisionBackend(ok=True, model=card_model, base_url=card_base,
                             api_key=card_key, followed_main=False)
    return VisionBackend(
        ok=False,
        message=f"主力模型 {main_name} 不带视觉，视觉卡没配齐（缺 {'、'.join(missing)}）——"
                f"到设置页把视觉模型的 {'、'.join(missing)} 补上，或给主力换带视觉的型号。")
