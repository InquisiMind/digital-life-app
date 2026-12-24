"""念出来之前的符号处理（2026-12-24 zhp：「TTS 调整一下，可跳过各种符号。
现在有的时候念这些符号太不好听了」）。

只管「写出来可以、念出来不好听」的那一类符号。引擎本来就念得好、或者本来就不出声的
一律不碰——百分之 / 大于等于 / 乘 / 除以 / 范围的「到」/ 句尾的「～」/ 括号引号只
停顿 / 日期 12/24 念成「12 月 24 日」/ C++ 念「加加」/ ℃ 念「度」。这是量出来的，
不是猜的：一轮「念出来再识别回来」的对照（真机豆包 tuanzi 音色，脚本
~/.cache/dl-tts-symbols/roundtrip.py）里——

    引擎念得难听                              这里的处置
    ──────────────────────────────────────   ─────────────────────────────────
    ↑ 念「上箭头」，两边留空格的 → 每个多出    箭头 → 一个空格（停一口气）
    两个音节（贴着字的 → 引擎念「到」）
    # 前面留空格时多念出两个音节               → 删
    贴着汉字 / 数字的 _ 念「下划线」           → 空格（send_message 引擎本来就念
                                               「send message」，这里只是把它做齐）
    夹在英文里的 / 一路念「斜杠」              左右有英文字母才换成空格；日期、
                                               「公交/地铁」原样留（引擎念「或」）
    != 念「感叹号等于」                        → ≠（引擎念「不等于」）
    网址念「冒号斜杠斜杠……问号等于」           只念域名
    1️⃣ 连数字一起吞了                         表情和变体选择符 → 删，数字留下
    № § ㊙ 念成怪词                            → 删
    整行的画线符 / 圆点                        整行拿掉（不然留一个空行出来停顿）

半角竖线 | 不归这里：_strip_markdown 剥表格时已把它转成逗号。识别器会听错
（测试句「数行数」被听成「竖行数」），读对照结果时别被它带偏。

纯函数，不碰配置不碰盘。唯一入口 skip_symbols()，由 voice_output._clean_text_for_tts
在剥完 markdown 之后调——所有出声都走 speak() 这一个口，所以只此一处。
"""

from __future__ import annotations

import html
import re

# 成片的图形字符：表情、装饰图形、画线符、各种箭头。按 Unicode 区块写，含义可查。
# 豆包大多本来就不出声，删它是为了两件事：键帽表情会连数字一起吞；云端合成失败
# 降级到本地引擎（kokoro / say）时这些会被念出名字。图形字符一律当「分隔」——
# 换成一个空格，再由末尾的空白整理收掉。
_GRAPHIC_RANGES = (
    (0x2190, 0x21FF),     # 箭头
    (0x2300, 0x23FF),     # 杂项技术符号
    (0x2500, 0x25FF),     # 制表符、方块元素、几何图形（─│├└ ■●▲▼）
    (0x2600, 0x26FF),     # 杂项符号（☀⚠♫）
    (0x2700, 0x27BF),     # 装饰符号（✅✓❌）
    (0x27C0, 0x29FF),     # 杂项数学符号 A/B、附加箭头（⟶）
    (0x2B00, 0x2BFF),     # 杂项符号和箭头
    (0x1F000, 0x1FFFF),   # 整个补充符号区：带圈字、全部表情
)
# 看不见的：零宽字符、变体选择符、键帽附加符、BOM
_INVISIBLE_RE = re.compile(
    "[\u200b-\u200f\u2060-\u2064\u20e3\ufe00-\ufe0f\ufeff"
    "\U000e0100-\U000e01ef]")
# 不看邻居就能定的三类（markdown 剥完还剩的 # 和 `、念成怪词的 № § ㊙ ※）
_DROP = frozenset("#＃`｀№§¶㊙㊗※")
# 当「分隔」的：下划线贴着字念「下划线」、全角竖线、圆点条目引擎不出声也不停顿
_SEP = frozenset("|｜_＿•‣⁃")
# 整行只有画线符 / 圆点 / 竖线：是分隔线或树形图的空行，整行拿掉，别留一个空行出来停顿
_RULE_LINE_RE = re.compile(
    r"^[ \t]*[\u2010-\u2015\u2022\u2023\u2043\u2500-\u257F_|·]+[ \t]*(?:\n|$)", re.MULTILINE)


def _circled(ch: str) -> str | None:
    """带圈 / 带括号 / 带点的数字和字母 → 原字符：①→1 ⑴→1 ⒈→1. Ⓐ→A ⓐ→a。

    豆包对 ① 不出声、对 ② 又念「二」，不如换成它一定念得对的普通数字。"""
    cp = ord(ch)
    if 0x2460 <= cp <= 0x2473:          # ①–⑳
        return str(cp - 0x2460 + 1)
    if cp == 0x24EA:                    # ⓪
        return "0"
    if 0x24EB <= cp <= 0x24F4:          # ⓫–⑳
        return str(cp - 0x24EB + 11)
    if 0x2474 <= cp <= 0x2487:          # ⑴–⒇
        return str(cp - 0x2474 + 1)
    if 0x2488 <= cp <= 0x249B:          # ⒈–⒛
        return f"{cp - 0x2488 + 1}."
    if 0x24B6 <= cp <= 0x24CF:          # Ⓐ–Ⓩ
        return chr(ord("A") + cp - 0x24B6)
    if 0x24D0 <= cp <= 0x24E9:          # ⓐ–ⓩ
        return chr(ord("a") + cp - 0x24D0)
    if 0x249C <= cp <= 0x24B5:          # ⒜–⒵
        return chr(ord("a") + cp - 0x249C)
    if 0x3251 <= cp <= 0x325F:          # ㉑–㉟
        return str(cp - 0x3251 + 21)
    if 0x32D1 <= cp <= 0x32DF:          # ㋑–㋟
        return str(cp - 0x32D1 + 36)
    return None


_CIRCLED = {chr(cp): out
            for cp in (*range(0x2460, 0x2500), *range(0x3251, 0x3260), *range(0x32D1, 0x32E0))
            if (out := _circled(chr(cp))) is not None}
_GRAPHIC_RE = re.compile("[" + "".join(f"{chr(lo)}-{chr(hi)}" for lo, hi in _GRAPHIC_RANGES) + "]")

# 网址：带协议头的整串，只留域名。网址里不会有汉字 / 全角字，所以见到就断——不然
# 「打开https://example.com这页」里贴着网址的「这页」会被当成网址的一部分吞掉
# （2026-12-24 拿真实数据回放抓到的）。句末的中西文标点同样不算网址的一部分。
_URL_RE = re.compile(
    r"""[A-Za-z][A-Za-z0-9+.\-]*://[^\s<>"'`，。；：！？、）】」』\u3000-\u303f\u3400-\u9fff\uff00-\uffef]+""")
_URL_HOST_CUT = re.compile(r"[/?#]")
_HOST_TAIL = ".,;:!?)]}'\""
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
_TAG_RE = re.compile(r"</?[A-Za-z][^<>]*>")
_ESCAPE_RE = re.compile(r"\\([\\\"'`*_{}\[\]()#+\-.!~<>=|@$%&^:/])")
_LITERAL_NL_RE = re.compile(r"(?<=[\u3400-\u9fff，。！？；：、）」』])\\n")
_ASCII_ARROW_RE = re.compile(r"<->|<=>|<==|==>|->>|=>|->|<-")
_NOT_EQUAL_RE = re.compile(r"!=(?!=)")
# 乘号：两侧是数字（可隔空格）的 * 引擎念「乘」，要留；其余残留的 * 是 markdown 没剥干净的
_MUL_RE = re.compile(r"(?<=\d) *\* *(?=\d)")
_MUL_KEEP = "\x00"
_SLASH_LETTER_RE = re.compile(r"(?<=[A-Za-z])/|/(?=[A-Za-z])")
# 句首 / 词首的 @ 是点名（引擎念「艾特」）；邮箱里的 @ 在词中间，原样留（引擎念 at）
_AT_START_RE = re.compile(r"(^|[\s（(「『“，。！？；：、])[@＠](?=\S)")
_BACKSLASH_BETWEEN_RE = re.compile(r"(?<=\S)\\(?=\S)")
_SPACES_RE = re.compile(r"[ \t\u00a0]{2,}")
_SPACE_BEFORE_PUNCT_RE = re.compile(r" +([，。！？；：、）】」』])")
_SPACE_AROUND_NL_RE = re.compile(r" *\n *")


def _url_host(m: re.Match[str]) -> str:
    rest = _URL_HOST_CUT.split(m.group(0).split("://", 1)[1], 1)[0]
    host = rest.rsplit("@", 1)[-1].rstrip(_HOST_TAIL)
    return host or " "      # file:/// 这种没有域名的：整串不念


def skip_symbols(text: str) -> str:
    """把「念出来不好听」的符号从要念的话里跳过去；念得好的原样留。

    纯字符串进、纯字符串出。不改字、不改语序，不碰句读和换行（换行 = 停顿）。
    """
    if not text:
        return text
    # 1) 标记语言残留：换行标签 → 换行，其余标签删，实体解码成它本来的字
    text = _BR_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html.unescape(text)
    # 2) 网址只念域名（要在斜杠规则之前，不然域名会被拆开）
    text = _URL_RE.sub(_url_host, text)
    # 3) 转义：\" → "，字面的 \n（只认跟在汉字 / 中文标点后面的）→ 换行
    text = _LITERAL_NL_RE.sub("\n", text)
    text = _ESCAPE_RE.sub(r"\1", text)
    # 4) 成对的 ASCII 记号
    text = _ASCII_ARROW_RE.sub(" ", text)
    text = _NOT_EQUAL_RE.sub("≠", text)
    text = _MUL_RE.sub(lambda m: m.group(0).replace("*", _MUL_KEEP), text)
    text = _RULE_LINE_RE.sub("", text)
    # 5) 逐个字符：带圈的还原、图形当分隔、其余按上面三张表（删 / 分隔 / 留）
    out: list[str] = []
    for ch in text:
        if ch in _CIRCLED:
            out.append(_CIRCLED[ch])
        elif _GRAPHIC_RE.match(ch):
            out.append(" ")
        elif ch in _DROP:
            continue
        elif ch in _SEP:
            out.append(" ")
        else:
            out.append(ch)
    text = "".join(out).replace(_MUL_KEEP, "*")
    text = _INVISIBLE_RE.sub("", text)
    # 6) 要看邻居的三个
    text = _SLASH_LETTER_RE.sub(" ", text)       # 英文里的斜杠（路径）→ 空格
    text = _BACKSLASH_BETWEEN_RE.sub(" ", text)  # 反斜杠夹在字中间 → 空格，其余下一行删
    text = text.replace("\\", "")
    text = _AT_START_RE.sub(r"\1", text)          # 点名的 @ → 删
    # 7) 空白整理：只收多余的和贴着标点 / 换行的，单个空格（= 一口小停顿）留着
    text = text.replace("\u00a0", " ")
    text = _SPACES_RE.sub(" ", text)
    text = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", text)
    text = _SPACE_AROUND_NL_RE.sub("\n", text)
    return text.strip()
