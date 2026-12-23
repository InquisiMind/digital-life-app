"""联网搜索 + 网页抓取（零 key，本网络唯一稳定可用的免费上游）。

历史：出厂自带过一份同名 MCP stdio server（mcp_ddg_search/mcp_ddg_fetch），
2026-12-23 zhp 拍板「业界都在转全部 CLI 化」后 MCP 面退役，同一份后端换成
CLI 直出（terminal 里 `web-search` 一行可用，cli_index 已登记）。检索逻辑
一个文件没动过：Bing 中国站抓取为主，ddgs 兜底。

CLI（web-search wrapper 指到本文件）：
    web-search search "query" [--max N]   → 标题/链接/摘要列表
    web-search fetch URL [--chars N]      → 剥标签后的正文文本

上游事实（2026-11-11 起实测，2026-12-23 复测仍成立）：
  - Bing 中国站 = 国内网络唯一稳定可达的免费搜索上游；
  - DDG/wikipedia/brave 等在本网络全超时（ddgs 兜底只对海外网络有意义）；
  - SearXNG 聚合（老 web_search 工具的后端）三个引擎全哑（baidu 解析错 /
    duckduckgo 超时 / google SSL 挂）——已随之退役。
"""

from __future__ import annotations

import re
import sys


def _bing_cn(query: str, max_results: int) -> list[dict[str, str]]:
    """Bing 中国站抓取（国内网络唯一稳定可达的免费上游，2026-11-11 实测；
    DDG/wikipedia/brave 等在本网络全超时）。"""
    import requests

    resp = requests.get(
        "https://cn.bing.com/search",
        params={"q": query, "count": str(max_results)},
        headers={"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"},
        timeout=10,
    )
    resp.raise_for_status()
    html = resp.text
    rows: list[dict[str, str]] = []
    # b_algo 结果块：<li class="b_algo">…<h2><a href="URL">TITLE</a></h2>…<p>SNIPPET</p>
    for block in re.findall(r'<li class="b_algo".*?</li>', html, re.S)[: max_results * 2]:
        m = re.search(r'<h2[^>]*><a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', block, re.S)
        if not m:
            continue
        href = m.group(1)
        title = re.sub(r"<[^>]+>", "", m.group(2)).strip()
        pm = re.search(r"<p[^>]*>(.*?)</p>", block, re.S)
        snippet = re.sub(r"<[^>]+>", "", pm.group(1)).strip() if pm else ""
        rows.append({"title": title, "href": href, "body": snippet})
        if len(rows) >= max_results:
            break
    return rows


def search(query: str, max_results: int = 6) -> str:
    """联网搜索。返回标题/链接/摘要列表，适合查时效性事实、新闻、资料。"""
    max_results = max(1, min(int(max_results or 6), 12))
    rows: list[dict[str, str]] = []
    err = ""
    try:  # 主后端：Bing 中国站（国内网络可达）
        rows = _bing_cn(query, max_results)
    except Exception as exc:  # noqa: BLE001
        err = f"bing: {exc}"
    if not rows:  # 兜底：DDG（海外网络可达）
        try:
            from ddgs import DDGS

            with DDGS() as ddgs:
                rows = [
                    {"title": r.get("title") or "", "href": r.get("href") or r.get("url") or "",
                     "body": r.get("body") or r.get("description") or ""}
                    for r in ddgs.text(query, max_results=max_results)
                ]
        except Exception as exc:  # noqa: BLE001
            err = f"{err} ddg: {exc}".strip(": ")
    if not rows:
        return f"search failed: {err}" if err else f"没有搜到「{query}」的结果。"
    out = []
    for i, r in enumerate(rows, 1):
        title = (r.get("title") or "").strip()
        href = (r.get("href") or r.get("url") or "").strip()
        body = (r.get("body") or r.get("description") or "").strip()
        out.append(f"{i}. {title}\n   {href}\n   {body[:300]}")
    return "\n\n".join(out)


def fetch(url: str, max_chars: int = 4000) -> str:
    """抓取网页正文（剥脚本/样式/标签后的纯文本），用于打开搜索结果细看。"""
    try:
        import requests
    except Exception:  # noqa: BLE001
        return "fetch unavailable: requests 库缺失"
    try:
        resp = requests.get(
            url, timeout=10,
            headers={"User-Agent": "Mozilla/5.0 (Macintosh) DigitalLife/1.0"},
        )
        html = resp.text
    except Exception as exc:  # noqa: BLE001
        return f"fetch failed: {exc}"
    html = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return "（页面无可提取正文）"
    max_chars = max(200, min(int(max_chars or 4000), 20_000))
    return text[:max_chars]


def _main(argv: list[str]) -> int:
    import argparse

    parser = argparse.ArgumentParser(
        prog="web-search",
        description="联网搜索 + 网页抓取（零 key；必应中国站主后端，ddgs 兜底）",
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_search = sub.add_parser("search", help="联网搜索（标题/链接/摘要）")
    p_search.add_argument("query", help="搜索词")
    p_search.add_argument("--max", type=int, default=6, help="最多返回几条（1-12，缺省 6）")

    p_fetch = sub.add_parser("fetch", help="抓取网页正文（剥标签纯文本）")
    p_fetch.add_argument("url", help="网页 URL")
    p_fetch.add_argument("--chars", type=int, default=4000, help="最多返回多少字符（200-20000，缺省 4000）")

    args = parser.parse_args(argv)
    if args.cmd == "search":
        print(search(args.query, args.max))
    else:
        print(fetch(args.url, args.chars))
    return 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
