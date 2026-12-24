"""vision_backend 解析器四情况表回归（2026-12-24 zhp「基于主力模型来决定」）。

背景：sense_image 的模型名/端点/Key 曾三样各解各的，实例层野键
`vision: deepseek-chat`（token-plan 网关上不存在的老型号名）压过系统层，
看图必 404 挂了一个多月。解析器定型：主力带视觉整套跟主力；卡必须三样
配齐才用；没配齐报人话，不发起注定失败的请求。
"""
import pytest


@pytest.fixture()
def be(monkeypatch):
    """打桩后的解析器：配置/主力链/视觉判定全部注入，不打真配置。"""
    import infrastructure.ai.vision_backend as vb

    state = {
        "merged_model": {},          # 合并配置的 model 段（含 vision 卡槽）
        "main": {"model": "", "base_url": "", "api_key": ""},
        "declared_capable": False,   # 实例 vision_capable 声明
    }

    monkeypatch.setattr(vb, "load_runtime_config", lambda: {"model": state["merged_model"]})
    monkeypatch.setattr(vb, "resolve_runtime_provider",
                        lambda config=None, requested=None: dict(state["main"]))
    monkeypatch.setattr(vb, "_declared_vision_capable", lambda iid: state["declared_capable"])
    return state


def resolve():
    from infrastructure.ai.vision_backend import resolve_vision_backend
    return resolve_vision_backend("i-test")


def test_main_capable_follows_main_whole_set(be):
    """情况①：主力带视觉（声明）→ 整套跟主力；实例 vision 野键被无视。"""
    be["main"] = {"model": "deepseek-v4.1-flash-1214",
                  "base_url": "https://token-plan.example/v1/", "api_key": "sk-main"}
    be["declared_capable"] = True
    be["merged_model"] = {"vision": "deepseek-chat"}   # 野键：必须被无视
    out = resolve()
    assert out.ok is True
    assert (out.model, out.base_url, out.api_key) == (
        "deepseek-v4.1-flash-1214", "https://token-plan.example/v1", "sk-main")
    assert out.followed_main is True


def test_main_capable_by_name_list(be):
    """情况①：主力带视觉（型号名单兜底，v4.1-flash 在名单）→ 同样整套跟主力。"""
    be["main"] = {"model": "deepseek-v4.1-flash-1214",
                  "base_url": "https://x.example/v1", "api_key": "k"}
    be["merged_model"] = {"vision": "stale-name"}
    out = resolve()
    assert out.ok is True and out.model == "deepseek-v4.1-flash-1214"


def test_main_no_vision_card_complete(be):
    """情况②③：主力不带视觉 ∧ 卡三样配齐 → 整套用卡。"""
    be["main"] = {"model": "some-text-only-model", "base_url": "https://x/v1", "api_key": "k"}
    be["merged_model"] = {"vision": "doubao-vision",
                          "vision_base_url": "https://ark.example/v3",
                          "vision_api_key": "sk-card"}
    out = resolve()
    assert out.ok is True
    assert (out.model, out.base_url, out.api_key) == (
        "doubao-vision", "https://ark.example/v3", "sk-card")
    assert out.followed_main is False


def test_main_no_vision_card_incomplete_no_doomed_call(be):
    """情况④：卡没配齐（缺端点/Key）→ ok=False 人话指路，不返回半个组合。"""
    be["main"] = {"model": "some-text-only-model", "base_url": "https://x/v1", "api_key": "k"}
    be["merged_model"] = {"vision": "doubao-vision"}   # 只有模型名=老 404 拼装
    out = resolve()
    assert out.ok is False
    assert out.model == "" and out.base_url == "" and out.api_key == ""
    assert "端点" in out.message and "Key" in out.message


def test_main_no_vision_no_card(be):
    """情况④：主力不带视觉、卡也没有 → 人话报主力型号+指路。"""
    be["main"] = {"model": "text-only", "base_url": "https://x/v1", "api_key": "k"}
    out = resolve()
    assert out.ok is False
    assert "text-only" in out.message


def test_main_chain_incomplete_honest_error(be):
    """主力链本身残缺（缺 Key）→ 如实报缺什么，不硬拼。"""
    be["main"] = {"model": "m", "base_url": "https://x/v1", "api_key": ""}
    out = resolve()
    assert out.ok is False
    assert "Key" in out.message
