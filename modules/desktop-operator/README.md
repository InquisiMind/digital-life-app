# deskop — 让 AI 助手在 Mac 上操作微信

一个本地模块：把微信的「看、读、发」做成工具，给任何支持 MCP 的 AI 助手（agent）用，人也可以直接敲命令行。识别走 macOS 自带的 Vision（本机、离线），不上传数据，不需要任何 API key。

## 功能

agent 接入后拿到 9 个工具：

| 工具 | 作用 |
|---|---|
| status | 现状：微信在不在、权限齐不齐、名单、配额 |
| sessions | 会话列表（未放行的名字打码） |
| read_chat | 读一个会话末尾的消息 |
| send_message | 发文字。模拟人逐段打字，发完自动核实 |
| send_file | 发本地文件、图片 |
| events | 取来消息（可长轮询） |
| send_result | 查排队消息发到哪了 |
| audit | 按链路查操作记录 |
| release | 把微信切回用户原来的会话 |

发送结果三态：`sent`（发出并核实）/ `failed`（没发出，可重发）/ `unknown`（先看一眼再决定，别盲目重发）。

安全默认收紧：发送名单默认只有「文件传输助手」，发给真人要先放行；配额限速；急停一条命令；名单外的会话名和消息一律打码。多 agent 各管各的会话是选配：会话绑定定向投递、agent 钥匙（独立配额、排队发送、完成通知）、全程审计。钥匙解决归属和配额，不防同机恶意进程。

## 怎么用

要求：macOS + 微信 4.2+。

1. **给权限**（只能人工授予）：系统设置 → 隐私与安全性，给运行它的那个应用（终端，或你的宿主 App）开 **辅助功能** 和 **录屏**。
2. **试一把**：

   ```bash
   ./deskop status                    # 微信在不在、权限齐不齐
   ./deskop allow 联系人名             # 放行要发的真人会话
   ./deskop send 文件传输助手 "你好"
   ```

3. **接 agent**：宿主的 MCP 配置里加一条 stdio 服务，命令填 `./deskop mcp`。不强制关联任何 agent 身份——不带钥匙直接用（全局名单和配额管着）；带 `agent` + `agent_key` 才有队列、独立配额、完成通知这些多 agent 能力。
4. **收消息（可选）**：

   ```bash
   ./deskop monitor on --webhook https://你的服务/hook --secret 密钥
   ```

   来消息就 POST 一段 JSON（哪个会话、谁、内容、时间）到你的地址，头带 `Authorization: Bearer 密钥`。你的服务回 2xx 算送达；404/410 算没人收；401/403 停止推送；其他状态码稍后重试。不开监控，工具照常能读能发。

5. **多 agent（可选）**：一台 Mac 一份模块管一个微信；多个 agent 共享它，靠「订阅 + 排队」互不打架。

   - **发钥匙**：`./deskop agents add 小满 --chats 张三` → 返回 `agent_key`（只显示一次）。之后 agent 带 `agent=小满` + `agent_key` 调发送工具，它的会话范围、配额（每分钟/每天）都按钥匙收紧。
   - **订阅（收件定向）**：`./deskop bind add 张三 --to 小满` → 张三来消息**只投给小满**（该会话自动进事件名单；payload 带 `agent_id`，收件方不用猜）。没绑定的会话广播给所有订阅方。每个订阅方各记各的投递进度，一个掉线不堵别人。
   - **排队（发送不抢）**：`mode=async` 立刻回 `{state:"queued", msg_id}`，单队列按提交顺序一条条发（不会两个 agent 抢微信），发完给提交者推一条完成事件；`mode=sync` 等发完再回。同一个 `client_msg_id` 只入队一次；服务重启时没发完的标 `unknown`，绝不自动重发。
   - **审计**：`./deskop audit --trace 编号` 从入队串到投递一条链看完。

## 须知

- 发送需要微信到前台：会等用户停手再操作，完成后自动切回原应用。
- 锁屏时什么都做不了；读一个会话会清掉它的未读。
- 状态目录 `~/Library/Application Support/desktop-operator`；`./deskop config init` 生成配置（名单、配额都在里面）。
- 命令行全集看 `./deskop --help`；给 agent 的操作手册在 `skills/mac_desktop_operator/`。
