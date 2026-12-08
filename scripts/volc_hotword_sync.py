#!/usr/bin/env python3
"""火山热词表同步（2026-12-09 zhp：火山有热词表导入能力，看能不能导入）。

为什么存在：流式 sauc 主链路当前零热词——握手只认 boosting_table_id
（volc_sauc.py），认知热词库只喂非流式请求级 data["hotwords"]。豆包
Seed-ASR 热词表=上传 TXT（每行一词+可选 `词|权重` 1-10，缺省 4），握手
带上 boosting_table_id 即全链生效——专有名词（浩普/Roborock…）与唤醒词
（小满/贝塔/小马，认知库未收录）一次补齐。

词表事实源（单一来源，本脚本不新造清单）：
  1. 唤醒词 = voice_router.instance_keywords_from_config（与 KWS 影子同源）
  2. 认知热词库 = apps/{iid}/data/hotwords.json（agent 自维护）

火山约束：每词 <10 字、无标点、TXT UTF-8、每表 5000 词、每应用 500 表；
唤醒词权重 |10，库词走缺省 4。过滤不过的词丢弃并在输出报数（诚实列）。

鉴权两档（2026-12-09 实测：豆包 access_token 不是 API Key，401 invalid
api key；管理 API 只认 X-Api-Key——火山语音新控制台创建）：
  - 有 key：--push 全自动 List→Update/Create，打印 BoostingTableID
  - 无 key：只生成词表文件，可控制台手动上传（自学习平台-热词管理）

用法：
  python3 scripts/volc_hotword_sync.py                # 生成词表文件
  python3 scripts/volc_hotword_sync.py --push         # 生成+API 同步（要 key）
  python3 scripts/volc_hotword_sync.py --set-id <ID>  # 回填实例配置热词表 ID
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_INSTANCE = "6f307170-b126-48d5-b549-663545a2c061"   # 小满（live root）
TABLE_NAME = "digital-life"                                  # 固定表名（幂等更新）
API_URL = "https://openspeech.bytedance.com/api/proxy/invoke"
WAKE_WEIGHT = 10
PUNC = re.compile(r"[，。？！,.?!：:；;、·—…\"'「」《》()（）\[\]【】\s/]")
MAX_CHARS = 9   # 火山「每热词少于10字」


# ── 词表来源 ──────────────────────────────────────────────────────────────

def load_ledger_words(instance_id: str) -> list[str]:
    """认知热词库（apps/{iid}/data/hotwords.json，list[str] 或 list[dict]）。"""
    try:
        from infrastructure.config import get_project_root
        root = Path(get_project_root())
    except Exception:
        root = Path(os.environ.get("L4_HOME", "."))
    p = root / "apps" / instance_id / "data" / "hotwords.json"
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return []
    out = []
    for item in data if isinstance(data, list) else []:
        w = item.get("word") or item.get("text") if isinstance(item, dict) else item
        w = str(w or "").strip()
        if w:
            out.append(w)
    return out


def load_wake_words(instance_id: str) -> list[str]:
    """唤醒词 = voice_router 单一来源（与 KWS 影子同构，异常降级空表）。"""
    try:
        from infrastructure.perception.voice_router import (
            instance_keywords_from_config,
        )
        from infrastructure.config import get_instance_app_config_path
        import yaml

        cfg = yaml.safe_load(
            Path(get_instance_app_config_path(instance_id)).read_text(encoding="utf-8")
        ) or {}
        return instance_keywords_from_config(cfg)
    except Exception:
        return []


def filter_words(words: list[str], seen: set[str]) -> tuple[list[str], int]:
    """火山约束过滤：无标点、<10 字、去重。返回（存活词, 丢弃数）。"""
    kept, dropped = [], 0
    for w in words:
        if PUNC.search(w) or len(w) > MAX_CHARS or w in seen:
            dropped += 1
            continue
        seen.add(w)
        kept.append(w)
    return kept, dropped


def build_table(instance_id: str) -> tuple[str, dict]:
    """组装词表文本。返回 (表文本, 报告)。唤醒词置顶带权重，库词走缺省。"""
    wake = [str(w).strip() for w in load_wake_words(instance_id) if str(w).strip()]
    seen: set[str] = set()
    wake, wake_drop = filter_words(wake, seen)
    ledger, ledger_drop = filter_words(load_ledger_words(instance_id), seen)
    lines = [f"{w}|{WAKE_WEIGHT}" for w in wake] + ledger
    report = {
        "wake": wake, "ledger": len(ledger),
        "dropped": wake_drop + ledger_drop, "total": len(lines),
    }
    return "\n".join(lines) + ("\n" if lines else ""), report


def table_file(instance_id: str) -> Path:
    from infrastructure.config import get_project_root
    return Path(get_project_root()) / "apps" / instance_id / "data" / "hotword_table.txt"


# ── 管理 API（API-Key 路；Action 走 query，参数走 JSON body） ─────────────

def _api_key() -> str:
    """X-Api-Key：env DIGITAL_LIFE_VOLC_API_KEY > local.yaml
    perception.hotword_api_key。缺失返回空（调用方降级只生成文件）。"""
    k = (os.environ.get("DIGITAL_LIFE_VOLC_API_KEY") or "").strip()
    if k:
        return k
    try:
        from infrastructure.config import get_system_config_path
        import yaml

        perc = ((yaml.safe_load(Path(get_system_config_path()).read_text(
            encoding="utf-8")) or {}).get("perception") or {})
        return str(perc.get("hotword_api_key") or "").strip()
    except Exception:
        return ""


def _invoke(action: str, key: str, body: dict) -> dict:
    """POST /api/proxy/invoke?Action=…（服务端 307 补尾斜杠，手动跟进）。"""
    url = f"{API_URL}?Action={action}"
    headers = {"Accept": "*/*", "Content-Type": "application/json",
               "X-Api-Key": key}
    data = json.dumps({"Action": action, "Version": "2022-08-30", **body}).encode()
    for _ in range(2):   # 最多跟一次重定向
        req = urllib.request.Request(url, data=data, method="POST",
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            loc = exc.headers.get("Location", "")
            if exc.code in (301, 302, 307, 308) and loc:
                url = loc if loc.startswith("http") else \
                    "https://openspeech.bytedance.com" + loc
                continue
            detail = exc.read().decode()[:300]
            raise RuntimeError(f"{action} HTTP {exc.code}: {detail}") from exc
    raise RuntimeError(f"{action} redirect loop")


def _find_table_id(key: str, app_id: str) -> str | None:
    """按名找已存在的表（响应里表数组字段名以实测为准——未持 key 未实测，
    兼容 Result 直接是数组或 Result.TableList/Tables 两种形状）。"""
    resp = _invoke("ListBoostingTable", key, {
        "AppID": app_id, "PageNumber": 1, "PageSize": 50, "PreviewSize": 0})
    result = resp.get("Result") or {}
    rows = result if isinstance(result, list) else (
        result.get("TableList") or result.get("Tables") or [])
    for row in rows:
        if isinstance(row, dict) and row.get("BoostingTableName") == TABLE_NAME:
            return str(row.get("BoostingTableID") or "")
    return None


def push_table(instance_id: str) -> None:
    """生成词表 + API 同步（有则 Update 全量覆盖，无则 Create）。"""
    text, report = build_table(instance_id)
    _write_table(instance_id, text, report)
    key = _api_key()
    if not key:
        print("未配 API key（env DIGITAL_LIFE_VOLC_API_KEY 或 local.yaml "
              "perception.hotword_api_key）——词表文件已生成，可控制台手动上传")
        return
    app_id = _app_id_from_local(None)
    if not app_id:
        print("local.yaml perception.doubao.app_id 缺失，无法定位火山应用")
        return
    table_id = _find_table_id(key, app_id)
    action = "UpdateBoostingTable" if table_id else "CreateBoostingTable"
    resp = _invoke_multipart(action, key, app_id, table_id, text)
    err = (resp.get("ResponseMetadata") or {}).get("Error")
    if err:
        print(f"API 错误: {err.get('Code')} {err.get('Message')}")
        return
    new_id = str((resp.get("Result") or {}).get("BoostingTableID") or table_id or "")
    print(f"表 ID: {new_id}（表名 {TABLE_NAME}，{report['total']} 词）")
    print(f"下一步: python3 scripts/volc_hotword_sync.py --set-id {new_id}"
          " 然后重启引擎")


def _invoke_multipart(action: str, key: str, app_id: str,
                      table_id: str, text: str) -> dict:
    """Create/Update 热词表：multipart/form-data（AppID/BoostingTableID/File）。"""
    boundary = "dl-hotword-boundary"
    parts: list[bytes] = []
    fields = [("AppID", app_id)]
    if table_id:
        fields.append(("BoostingTableID", table_id))
    fields.append(("BoostingTableName", TABLE_NAME))
    for name, value in fields:
        parts.append(
            f"--{boundary}\r\nContent-Disposition: form-data; "
            f"name=\"{name}\"\r\n\r\n{value}\r\n".encode())
    parts.append(
        (f"--{boundary}\r\nContent-Disposition: form-data; name=\"File\"; "
         f"filename=\"hotwords.txt\"\r\nContent-Type: text/plain\r\n\r\n"
         ).encode() + text.encode("utf-8") + b"\r\n")
    parts.append(f"--{boundary}--\r\n".encode())
    body = b"".join(parts)
    url = f"{API_URL}?Action={action}"
    headers = {"Accept": "*/*",
               "Content-Type": f"multipart/form-data; boundary={boundary}",
               "X-Api-Key": key}
    for _ in range(2):
        req = urllib.request.Request(url, data=body, method="POST",
                                     headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as exc:
            loc = exc.headers.get("Location", "")
            if exc.code in (301, 302, 307, 308) and loc:
                url = loc if loc.startswith("http") else \
                    "https://openspeech.bytedance.com" + loc
                continue
            raise RuntimeError(
                f"{action} HTTP {exc.code}: {exc.read().decode()[:300]}") from exc
    raise RuntimeError(f"{action} redirect loop")


def _app_id_from_local(_unused) -> str:
    try:
        from infrastructure.config import get_system_config_path
        import yaml

        perc = ((yaml.safe_load(Path(get_system_config_path()).read_text(
            encoding="utf-8")) or {}).get("perception") or {})
        db = perc.get("doubao") or {}
        return str(db.get("app_id") or "").strip()
    except Exception:
        return ""


# ── 本地动作 ──────────────────────────────────────────────────────────────

def _write_table(instance_id: str, text: str, report: dict) -> None:
    p = table_file(instance_id)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")
    print(f"词表文件: {p}  唤醒词{len(report['wake'])}+库词{report['ledger']}"
          f"={report['total']} 条（丢弃 {report['dropped']}：超9字/含标点/重复）")


def set_table_id(instance_id: str, table_id: str) -> None:
    """回填实例 app.yaml perception.stream_asr.hotword_id（行级保护其余字段）。"""
    from infrastructure.config import get_instance_app_config_path
    import yaml

    path = Path(get_instance_app_config_path(instance_id))
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    perc = cfg.setdefault("perception", {})
    stream = perc.setdefault("stream_asr", {})
    old = stream.get("hotword_id") or ""
    stream["hotword_id"] = table_id
    path.write_text(
        yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False),
        encoding="utf-8")
    print(f"实例配置已回填 hotword_id: {old or '—'} → {table_id}（重启引擎生效）")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--instance", default=DEFAULT_INSTANCE)
    ap.add_argument("--push", action="store_true", help="API 同步到火山")
    ap.add_argument("--set-id", metavar="ID", help="回填实例配置热词表 ID")
    args = ap.parse_args()

    if args.set_id:
        set_table_id(args.instance, args.set_id.strip())
        return 0
    if args.push:
        push_table(args.instance)
        return 0
    text, report = build_table(args.instance)
    _write_table(args.instance, text, report)
    return 0


if __name__ == "__main__":
    sys.exit(main())
