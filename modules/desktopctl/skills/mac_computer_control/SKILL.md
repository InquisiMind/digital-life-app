---
name: mac_computer_control
description: 通用原子操作说明书（desktopctl，任何 app）；微信专线见技能 mac_desktop_operator；先激活前台再动手
version: 2.1.0
platforms: []
---

# 操作这台 Mac——总说明书

**判断是你的事，工具只负责动手。** 原则一句话：先看、再动手、动手后核对。

## 家族分工

| 家族 | 管什么 | 入口 |
|---|---|---|
| `desktopctl` | 任何 app 的通用原子操作：截图（系统 screencapture，mss 已于 12-29 删除）、按一句描述定位、点击/长按/右键/双击/按下松开/拖拽、打字、按键、滚轮、窗口枚举/激活/关闭、AX 树、读会话标题 | terminal：`desktopctl` |
| `desktop-wechat` | 微信专线（点名会话发消息/读消息/收事件）——用法见技能 `mac_desktop_operator` | terminal：`desktop-wechat` |
| `vision_follow` 工具 | 持续喂画面，两档源：`desktop`（整桌远景）/ `front`（跟前台窗口近景）；开关它，别反复手动截图凑 | 工具面 |
| osascript | 音量、菜单栏这类系统面（下文两条保留路径） | terminal |

**微信内的一切操作用 `desktop-wechat`**——它的 send 点名会话；desktopctl 的
`send`/`type` 只是对"当前键盘焦点"的裸动作，没有会话概念，微信里用它等于盲发。
用法见技能 `mac_desktop_operator`；desktopctl 语法不背：`desktopctl --help` 现场查。

## 铁律（不守就是盲操作）

1. **先切前台，再动手。** 截图/定位的画幅默认取前台应用的窗口——前台不是目标
   app 就取错窗；微信失焦会自己收掉搜索浮层；打字按键只到前台 app。
   `desktopctl activate --window <id>` 是请求激活（macOS 14+ 系统不保证切换成功）；
   **最可靠是点它的标题栏**——点击即激活，与真人同语义。
2. **动手前先 `screenshot` 看现状。** 帧随结果回流成你的视觉输入，不用第二只眼。
3. **点完核对落点回证。** 按描述定位的 click 结果带落点小图，看图核对是不是点中了目标；
   不是就 screenshot 看现状、换更具体的说法重定位。（坐标模式 `--x/--y` 默认不拍回证
   ——省 0.5 秒；要核对就加 `--shot`。）
4. **打字先聚焦。** `desktopctl type --target <输入框描述>` 会先点目标聚焦；不带
   target 就是打到当前焦点——结果里 `focused_by_click:false` 是落空预警（微信
   AX 树查不到焦点，没有第二只眼替你确认）。回车单独 `desktopctl key --key Return` 发。
5. **绝不自己拿截图像素坐标去点。** `ocr.swift` / 截图量出来的 [x,y] 是**物理像素**（本机截屏 3420x2214），点击吃的是**逻辑点**（1710x1107）——**Retina 下差 2 倍**。要定位就用 `click --target "描述"`（定位模型自己换算）；万不得已手工算坐标，先 `sips -g pixelWidth` 取宽度、除回逻辑分辨率再报。2026-12-27 我按未换算坐标点 ZCode 输入框，偏到框外、连粘十几遍都是空。
6. **结果字段读完再动手。** `locate_failed`=没找到（换说法：带位置/颜色/邻居元素）；
   `scene_changed`=画面在动（等一两秒再来）；`frame`=这一眼用的是谁的窗口帧。

## 鼠标动作（2026-12-29 定性：一个方法 + 参数定动作）

**不拆成四个方法**——就 `click` 一个入口，位置之外的动作用参数定：

| 想要的动作 | 怎么给 |
|---|---|
| 左键单击 | `click --x 624 --y 358` |
| 右键 | `click --x … --y … --button right` |
| 双击 | `click --x … --y … --count 2` |
| 长按（按住再松） | `click --x … --y … --hold-ms 1200`（不填 = 普通单击；长按时长是动态值，要多久填多久） |
| 按下 / 松开（分开两步） | `mouse-down --x … --y …` / `mouse-up`（可带坐标＝先移过去再按） |
| 拖拽 | `drag --src-x … --src-y … --dst-x … --dst-y …`（= 按下 → 沿轨迹移动 → 松开） |

- **鼠标移动走类人轨迹**：缓动（起步慢—中段快—收尾减速）+ 随机弧 + 轻微抖动，
  不瞬移（弯曲量 `min(8px, 4%)`，12-29 从 18px 调小过）。
- **坐标报截图坐标**（1024×663 那张图上量到的位置），工具自己换算物理像素——**绝不自己乘倍数**。
  换算错了的现象是点偏到旁边文字上（12-29 实踩：量错点，不是算错倍数）。
- 位置能给描述就优先给 `--target "…"`（AX/OCR/视觉模型三级定位）；屏幕上有画面时
  **直接看图量坐标给 `--x/--y`**，别再调视觉模型——那是 4 秒起步的往返。
- `sense_image` 只用来「查看一个具体的 URL / 图片附件」，不是截屏定位工具。要读屏幕内容、
  读文档时**先 `vision_follow(true)`**，让画面每轮自己带过来。

## 标准流程（observe → act → re-observe）

1. `desktopctl windows` 找目标 app 的 window_id（认 owner+标题，别猜编号）。
2. `desktopctl activate --window <id>`，再点它标题栏确保真到前台。
3. `desktopctl screenshot --window <id>` 看画面（帧自动回流）。
4. `desktopctl click --target "一句完整的描述" --window <id>`（带位置/颜色/邻居；
   不带 --window 时画幅自动跟前台应用）。
5. 看落点回证；不对就重定位。
6. 输入：`type --target 输入框描述` 打字，`key --key Return` 发送。
7. `screenshot` 复核结果（气泡出现了吗/状态变了吗）。
8. 微信会话用完 `desktop-wechat release` 切回用户原来开着的。

## 画面从哪来（帧总账速览）

图进你上下文只有三条路，各记一行总账（谁家的帧可查账）：
- **消息直传**：人发消息带的图（飞书/控制台/CLI 截图事件）——唤醒组装时挂进 prompt。
- **视觉跟随**：跟随开着时唤醒后台拍的当前画面（预取，最多等 1 秒）。两档源：`desktop`=整桌远景、`front`=跟前台窗口近景（你在操作哪个 app，近景就是它）。
  跟随帧和截图帧不是一张图——跟随给持续大局，截图给当场定格与点击回证；看不到画面先开 vision_follow，再截图。
- **中途注入**：对话进行中新来的带图事件（你干活时别人又发图）——下一轮请求前插入。
出身看文件名：`screen_*=CLI 截图`、`evi_*=点击落点回证`、`follow_*=跟随帧`。
已知边界：你用 sense_image 主动重看的图不走这本账。

## 保留路径：音乐与音量（osascript，11/14 实测）

- 判断/切换播放用菜单栏，不靠截图猜图标：
  `osascript -e 'tell application "System Events" to tell process "NeteaseMusic" to click menu item "播放" of menu "控制" of menu bar item "控制" of menu bar 1'`
  （菜单项变"暂停"=在放）。
- 音量：`osascript -e 'set volume output volume N'`（读数 `get volume settings`）。

## 退役说明（别再按这些找）

旧 `computer_*` MCP 工具、`macctl` CLI、HTTP 直调面已全部退役——旧技能里教它们的
段落作废。微信的日常与手动兜底都收在 `mac_desktop_operator` 一份手册里。
