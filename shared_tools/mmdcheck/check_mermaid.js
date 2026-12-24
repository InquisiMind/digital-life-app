#!/usr/bin/env node
/* mermaid 出图前自检：把 Markdown 里所有 ```mermaid 围栏逐块过一遍官方解析器。
   用法: node check_mermaid.js <file.md> [...]
   退出码 0=全通过 1=有失败 2=环境缺失
   依赖：本文件同目录或上级有 node_modules/jsdom + 生产页那份 mermaid.min.js。 */
const fs = require('fs'), path = require('path');

function loadDeps() {
  let jsdom;
  try { jsdom = require('jsdom'); }
  catch (e) {
    for (const p of [process.env.JSDOM_PATH || '', '/opt/mmdcheck/node_modules', path.join(__dirname, 'node_modules')]) {
      if (!p) continue;
      try { jsdom = require(path.join(p, 'jsdom')); break; } catch (_) {}
    }
  }
  if (!jsdom) { console.error('缺少 jsdom：npm i jsdom（或设 JSDOM_PATH）'); process.exit(2); }
  const mmdPath = process.env.MERMAID_JS ||
    '/opt/digital-life/business/consulting/web/customer/vendor/mermaid.min.js';
  if (!fs.existsSync(mmdPath)) { console.error('找不到 mermaid.min.js：' + mmdPath); process.exit(2); }
  return { jsdom, mmdPath };
}

async function main() {
  const { jsdom, mmdPath } = loadDeps();
  const files = process.argv.slice(2);
  if (!files.length) { console.error('用法: node check_mermaid.js <file.md> ...'); process.exit(2); }

  const dom = new jsdom.JSDOM('<!doctype html><html><body></body></html>', { pretendToBeVisual: true });
  const w = dom.window;
  Object.defineProperty(globalThis, 'navigator', { value: w.navigator, configurable: true });
  for (const k of ['window', 'document', 'DOMParser', 'MutationObserver', 'getComputedStyle', 'HTMLElement', 'SVGElement', 'Element', 'Node']) {
    if (!(k in globalThis)) globalThis[k] = k === 'window' ? w : w[k];
  }
  globalThis.window = w;

  const src = fs.readFileSync(mmdPath, 'utf8');
  new Function(src)();
  const mermaid = w.mermaid || globalThis.mermaid;
  if (!mermaid) { console.error('mermaid 未挂载'); process.exit(2); }
  mermaid.initialize({ startOnLoad: false, securityLevel: 'strict' });

  let bad = 0, total = 0, n = 0;
  for (const f of files) {
    const md = fs.readFileSync(f, 'utf8');
    const blocks = [];
    const re = /```mermaid\s*\n([\s\S]*?)```/g;
    let m;
    while ((m = re.exec(md))) blocks.push({ src: m[1], line: md.slice(0, m.index).split('\n').length });
    if (!blocks.length) { console.log(`${f}: 无 mermaid 图`); continue; }
    for (const b of blocks) {
      total++; n++;
      try {
        await mermaid.parse(b.src);
        console.log(`  ${f}#${n} (第 ${b.line} 行起): OK`);
      } catch (err) {
        bad++;
        const msg = String((err && (err.str || err.message)) || err).split('\n').filter(Boolean);
        console.log(`  ${f}#${n} (第 ${b.line} 行起): FAIL`);
        msg.slice(0, 4).forEach(l => console.log('      ' + l));
      }
    }
  }
  console.log(`\n共 ${total} 块，失败 ${bad} 块`);
  process.exit(bad ? 1 : 0);
}
main();
