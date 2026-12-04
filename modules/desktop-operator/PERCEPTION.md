# wechat-perception

微信桌面端的感知服务（macOS，只读）。对识流 AI 助手里放在云端的五个感知能力——布局检测、未读红点、消息检测、视觉定位、
视觉判定——给出本机的实现：无障碍树优先，取不到的用像素规则和本机文字识别，最后才调视觉模型。常态下不调模型、不出本机、
不抢前台。

独立模块，不依赖 digital-life 或任何宿主应用。设计与依据记在设计笔记里（工作区的 `wechat-desktop-operator/PERCEPTION.md`，
第 9 节是实测结果），没有随模块放进仓库。动作、安全、入站事件和对外接口在 `src/desktop_operator/` 里，那边才是接进别的系统的那一个。

## 现在能做什么

环境：微信 4.2.0、macOS 26.4.1、2 倍屏。下面的"已验证"都是在这台机器上只读实测的。

| 能力 | 对外的接口 | 结果从哪来 | 已验证 |
|---|---|---|---|
| 布局检测 | `layout()` | 无障碍树；缺"聊天"入口且配了视觉模型时用它补一个点 | 各区域的框，四条位置校验规则全过 |
| 未读红点 | `unread()` | 会话行标题里的"[N条]"；截图里的红色圆点做交叉校验 | 12 行有未读的条数和圆点都对上 |
| 消息检测 | `read_chat()` | 文字来自无障碍树，左右来自像素规则 | 左右和气泡颜色互相印证 |
| 不截图的一次读 | `read_chat(pixels=False)`、`peek()` | 只读无障碍树；左右判不了，留空 | 只想省一次截图时用（常驻进程不必靠它，见下面的截图约束） |
| 视觉定位 | `ground()` | 无障碍树按标题找；找不到才让视觉模型看图 | 无障碍树这一级 |
| 视觉判定 | `ask()` | 只能由视觉模型回答，必须严格回答 1 或 0 | 没有真机验证（需要密钥，且会把截图发给外部服务） |
| 另读 | `sessions()`、`input_state()`、`verify_chat()`、`ocr()` | 无障碍树、本机文字识别 | 标题栏的本机识别结果包含无障碍树给的标题 |

一次完整自检 1.2~2.5 秒，其中无障碍树 10~90 毫秒，截图（经截图助手）70~100 毫秒，本机文字识别 280~570 毫秒。

## 安装

需要 Python 3.12 以上和 [uv](https://docs.astral.sh/uv/)。

```bash
cd wechat-perception
uv venv --python 3.12
uv pip install --python .venv/bin/python -e ".[dev]"
```

截图不是这个 Python 进程自己截的，而是交给一个单独编译的小程序（截图助手，`src/wechat_perception/native/capture.c`，原因见"已知限制"）。
它第一次用到时现场编译，需要系统的命令行工具（`xcode-select --install`），编好后放在 `~/Library/Caches/wechat-perception/`。

## 权限

运行它的程序（终端、IDE、以后的 agent 宿主）要两项系统权限，在"系统设置 → 隐私与安全性"里给：

- **辅助功能**：读无障碍树。
- **录屏与系统录音**：截窗口。动手截的是上面说的截图助手，它是被运行它的程序拉起来的，授权按后者算。

没有权限时会带着原因失败，不会猜。**屏幕锁定时感知不可用**：锁屏后无障碍树不再暴露界面内容，服务在每次调用前检查锁屏状态，
锁着就带着原因失败。无人值守要把系统的自动锁屏关掉。

## 运行自检

```bash
.venv/bin/wechat-perception            # 对本机微信把每个接口跑一遍，输出经过掩码的报告
.venv/bin/wechat-perception --json     # 机器可读
.venv/bin/wechat-perception --trace    # 末尾附上每次调用的来源、耗时
```

自检只读：不写、不点、不发。文字一律掩码成"长度加短哈希"，只有界面固定标签、时间、数字保留类别；会话行和消息另附字符画，
只画"哪里有内容、哪里有红色"。有未读的行会画头像那一角，圆点应当压在头像右上。退出码 0 表示全部通过。

示例（截自真机，名称已掩码）：

```
== 会话
成功，来源 ax，置信 1.00，79 毫秒，经过 pixel:red_badge
#00 S(3#e48fc0)  未读 [5条]  时间 [time]  标记 无  圆点 有（211 像素，置信 0.95）  行框 (60,201 337x65)
#01 S(15#232a3f)  未读 [4条]  时间 [time]  标记 消息免打扰  圆点 有（230 像素，置信 0.94）  行框 (60,266 337x65)

== 未读
成功，来源 ax，置信 0.97，63 毫秒，经过 pixel:red_badge
有未读：True；共 200 条；有未读的行 12 个；聊天入口有角标：False
```

## 在代码里用

```python
from wechat_perception.fusion import Perceiver

perceiver = Perceiver.with_env_vlm()          # 视觉模型兜底按环境变量配；没配就不启用
# 常驻的进程要写成 Perceiver.with_env_vlm(capture="helper")：只用截图助手截图，见"已知限制"

layout = perceiver.layout()                   # Result[Layout]：search_bar / chat_entrance / input_area / header / chat_main
unread = perceiver.unread()                   # Result[Unread]：has_unread / total / row_badges / dot_missing
chat = perceiver.read_chat(limit=8)           # Result[Observation]：messages / last_role / fingerprint
quiet = perceiver.read_chat(limit=8, pixels=False)          # 不截图：每条的 role 是 None
peeked = perceiver.peek()                     # Result[Peek]：会话行、输入状态、当前会话露出来的消息，一次无障碍树读全
point = perceiver.ground("发送").data.points["target"]      # 全局屏幕逻辑点
is_open = perceiver.verify_chat("张三").data.value
```

每个接口都返回 `Result`：`ok`、`data`、`source`（ax / pixel / ocr / vlm / host）、`confidence`、`fallbacks`、`error`、`detail`。
异常不会抛给调用方，都收成一次失败的返回。

**坐标**一律是全局屏幕逻辑点，左上角为原点，`(left, top, right, bottom)`，右下为开区间。无障碍树的行框和窗口列表本来就是
这个坐标；截图像素由 `Frame.to_pixels / to_global` 换算；视觉模型给的千分比走同一条换算。

## 视觉模型兜底（可选）

配了三个环境变量才启用，走 OpenAI 兼容的 `chat/completions`：

```bash
export WX_PERCEPTION_VISION_BASE_URL="https://open.bigmodel.cn/api/paas/v4"
export WX_PERCEPTION_VISION_API_KEY="..."
export WX_PERCEPTION_VISION_MODEL="glm-4.6v"
export WX_PERCEPTION_VISION_OPTIONS='{"thinking": {"type": "disabled"}}'   # 可选，随请求附带的额外字段
```

定位只发目标所在的那一块（长边不超过 900 像素），坐标按所发图片的千分比作答，回来后再过位置校验。是非判定只认严格的 1 或 0。
`wechat-perception --vlm` 会把标题栏的截图发给模型做一次示意性的判定，其余情况不调。

## 怎么做到的

**来源的顺序**：无障碍树 → 像素规则、本机文字识别 → 视觉模型。高一级给出了结果就不再往下走，本次走了哪条路径记在
`Result.fallbacks` 和 trace 里。

**无障碍树给的**：各区域的框和标识、消息原文、会话行标题、输入框的值、"发送"按钮是否可用、当前聚焦元素。
会话行标题按行的形态是：名称；未读时有一行以"[N条]"开头，后面可能直接跟着预览；预览（可多行）；时间；"消息免打扰""已置顶"
这类固定标记。`apps/wechat/snapshot.py` 负责拆它。

**像素规则补的两样**（`pixels.py`）：

- *消息是谁发的。* 无障碍树里气泡是整行等宽、没有子元素、没有方向属性。在行内找内容占的水平范围：我发的头像贴右缘、
  气泡是绿的；对方发的头像贴左缘、气泡是白的。哪边空得少就靠哪边。只取和聊天主区相交的那一截来判。
- *未读红点。* 压在头像右上角，直径 9 点的实心圆，颜色 #FA5151。找一块同色的连通区域，要求大小像圆点、够实心、不碰查找范围
  的边界——头像本身可能是红的，名称开头可能有红色 emoji，所以不能数红像素。

**位置合法性校验**（`validate.py`）：识流不直接信检测结果，先过一遍几何约束（聊天入口必须在左侧导航区、输入区必须在窗口
底部、标题栏和输入区之间要留出聊天主区……）。规则移植过来，写成相对窗口的比例，三种来源的结果都过同一套校验。

## 目录

```
src/wechat_perception/
  types.py        共用类型与坐标约定        geometry.py   框的几何、安全取点
  target.py       找微信窗口、锁屏状态      frame.py      截窗口、像素与逻辑点互转、区域差异
  ax_provider.py  无障碍树的只读访问        pixels.py     左右规则、红点规则
  ocr_provider.py 本机文字识别（Vision）    vlm_provider.py 视觉模型兜底
  validate.py     位置合法性校验            fusion.py     对外的接口与来源阶梯
  trace.py        本地轨迹                  cli.py        只读自检命令
  apps/wechat/    微信的选择器表和界面解析
  native/capture.c  截图助手：一段 C，只截一个窗口、把像素写到标准输出就退出
tests/            161 个单元测试，不依赖 macOS 框架
```

系统框架一律在函数内惰性导入，包本身可以在任何平台上导入；测试全部用合成数据和替身，在任何平台上都能跑。

```bash
.venv/bin/python -m pytest
```

## 已知限制

- **只在上面那套环境上验证过。** 深色主题、1 倍屏、微信别的版本都没试。阈值的依据都是 2 倍屏浅色主题的实测值，按逻辑点写、
  随缩放比换算，但换环境后应当重跑自检、看字符画核对。
- **界面在动的时候行框和像素会错开。** 实测锁屏动画进行到一半时错开约 14 点。条数不受影响；红点查找范围向上放宽了 14 点；
  有条数却找不到红点时会连截两帧确认列表是不是在滚动（`detail["moving"]`）。按行框去点之前先等界面停下。
- **"聊天"入口按钮没有角标。** 微信 4.2.0 有未读时也没有，所以 `entrance_badged` 恒为 False，不能拿它当未读信号。
- **媒体和系统提示判不出左右**，`role` 为空，`last_role` 也跟着为空，不拿更前面那条冒充。
- **只读。** 这个模块不写、不点、不发；动作层的实测结论在 `../wechat-desktop-operator/PERCEPTION.md` 第 10 节：在已经打开的
  会话里写和发都能在后台完成，切换会话必须让微信到前台 1~2 秒。
- **同一个可执行文件，不能有两个进程同时截图。** 实测（macOS 26.4.1）：截图要经系统的 `replayd`，它按可执行文件的路径认客户端。
  同一路径的两个进程都截过图，就互相把对方顶掉，每次截图卡满 30 秒才失败；换一个可执行文件就没事，对方一退出也立刻恢复。
  几个虚拟环境往往指向同一个解释器，所以这条比看上去容易踩（起先以为的是"全机只能有一个进程截图"，说大了）。
  应对是**截图助手**：`capture="helper"` 时每截一帧起一个单独编译的小程序，截完就退，不和任何常驻进程冲突；一帧 70~100 毫秒，
  像素和本进程截图逐点一样。默认的 `auto` 是有助手就用助手，编不出来（没有系统的命令行工具）才退回本进程直接截，`helper`
  则带着原因失败。常驻的进程要传 `helper`；`capture="in-process"` 留给做完就退出的一次性进程，这条路仍带进程级的租约
  （最多等 5 秒）。`read_chat(pixels=False)` 和 `peek()` 是只想省一次截图时用的。查证过程见 `../wechat-desktop-operator/PERCEPTION.md` 第 11 节。
- **没有跨调用的布局缓存。** 读一次无障碍树很快，每次现读。

## 隐私

自检的输出经过掩码，不写任何文件。默认不调用任何外部服务。本机文字识别用的是系统框架，不出本机。只有显式配置视觉模型并走到
兜底时，才会把截图的局部发给所配的接口。
