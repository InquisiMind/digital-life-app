"""自带 DDG 搜索 MCP server（出厂即活的联网检索，零 key）。

为什么自带而不是让用户 uvx nickclyde/duckduckgo-mcp-server：终端用户机器上
没有 uv/npm——社区 stdio server 的启动链在我们交付包里走不通；DDG 检索
本身就一个库调用（ddgs），随包自带是唯一出厂可活形态。

启动（stdio，由 mcp_client 按 mcp.servers.ddg 配置拉起）：
    <引擎 python> infrastructure/mcp_servers/ddg_search.py

配置（config/local.yaml，@python 由 mcp_client 解析为当前引擎解释器）：
  mcp:
    servers:
      ddg:
        transport: stdio
        command: "@python"
        args: ["infrastructure/mcp_servers/ddg_search.py"]

工具：
  - search(query, max_results=6)  → DDG 网页检索（标题/链接/摘要）
  - fetch(url, max_chars=4000)    → 网页正文抓取（requests+正则剥标签，
    够 search 配套的"打开看看"用；不上重解析器）
"""

from __future__ import annotations

import re

from mcp.server.fastmcp import FastMCP

mcp = FastMCP("ddg-search", instructions="DuckDuckGo 网页检索与网页抓取（零 key）")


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


@mcp.tool()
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


@mcp.tool()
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


if __name__ == "__main__":
    mcp.run(transport="stdio")
