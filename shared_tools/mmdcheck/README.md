# mmdcheck — mermaid 出图前语法自检

把 Markdown 里所有 ` ```mermaid ` 围栏逐块过官方解析器（用的是客户页那份
`business/consulting/web/customer/vendor/mermaid.min.js`，版本与线上一致）。

## 用法

```bash
node check_mermaid.js <文件.md> [更多.md ...]
```

退出码：`0` 全通过 / `1` 有失败 / `2` 环境缺失。

## 环境

- Node（生产 v22 已具备）
- `jsdom`：生产装在 `/opt/digital-life/shared_tools/mmdcheck/node_modules`
  （`npm i jsdom` 即可）。本地跑可设 `JSDOM_PATH` 指向装了 jsdom 的目录。
- mermaid 路径默认取生产 vendor 位置；本地跑设
  `MERMAID_JS=<repo>/business/consulting/web/customer/vendor/mermaid.min.js`

## 为什么有它

模型会写 `c4[(["收到证书"])]` —— 外层方括号又套了合法的体育场形 `(["…"])`，
整块 mermaid 报 `Parse error ... got 'SQS'`，客户页显示「图渲染失败」。
这类错误纯机械可判，不该靠人眼发现。形状规则写在
`apps/srs2-ba-def/skills/ba-process/SKILL.md` 的「节点形状总表」。
