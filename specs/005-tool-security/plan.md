# 005 · 技术方案

## 架构总览

```
模型自觉（提示词，软）
  ↓ 失守
应用层守卫（新模块 infrastructure/security/guard.py）：路径白名单 + 风险分级 + 授权卡决策
  ↓ 失守（terminal 内 echo > /etc/hosts 绕过应用层）
OS 层 sandbox-exec：profile 动态生成（内核强制）
```

两层正交：三档 policy 管流程（要不要弹卡）；seatbelt 管能力上限（放行了也写不出工作区）。

## 模块归属（单一归属，契约清晰）

- **infrastructure/security/guard.py**（新）：风险分级表、路径归一化+白名单校验、
  授权决策（含挂起-恢复）、profile 生成。唯一安全真源。
- **domain/capability/lifecycle.py**：register_tool 加 `risk` 字段（默认按前缀推断）。
- **infrastructure/ai/agent.py**：工具分发处统一过守卫（一个入口，不在各工具散落）。
- **application/api/**：授权请求 WS 下行 + 决定回传路由。
- **前端**：授权卡组件（执行时间线内联）+ 系统设置三档。
- **实例配置**：`security.policy / allowed_paths / allowed_patterns`（config_center FIELDS）。

## 关键设计

### 路径守卫（FR-1）
- 归一化：`Path.resolve()`（解 `..` 与 symlink）后比较前缀
- 白名单：工作区根 `apps/{iid}/` + `security.allowed_paths`
- 引擎自身代码目录（ROOT 的 gateway/domain/infrastructure 等）进 deny 集合：
  即使在授权目录内也不可写（FR-5 的一部分——agent 改自己=自扩权）

### seatbelt（FR-2）
- `sandbox-exec -p "<profile>" bash -c "<cmd>"`；profile 模板：
  `(allow default) (deny file-write*) (allow file-write* (subpath "<工作区>") (subpath "<授权目录>..."))`
  ——读默认放行（单机个人助手要能读用户资料做任务），写收紧。
- 网络默认放行（第一期）；第三刀再评估出站白名单。
- `sandbox-exec` 不存在/执行失败 → fail-closed：拒绝执行该命令，返回结构化错误。
- profile 含授权目录变化即重新生成（缓存按白名单内容 hash）。

### 授权卡（FR-3）
- 数据流：工具调用 → 守卫判定需确认 → 生成 auth_request（uuid）→ WS 下行
  `{type:"auth_request", id, tool, summary, risk}` → agent 协程挂起（asyncio.Event）
- 前端：时间线内联卡片四选 → WS 回传 `{type:"auth_decision", id, decision}`
  （decision: once/session/allow_pattern/deny）→ 守卫放行或拒绝
- 超时 120s = deny（fail-closed）
- `session` 决定存会话内存（会话结束清）；`allow_pattern` 写实例配置

### 永不自动名单（FR-5）
- 内置：`trading` 工具集下单类、`register_tool`（自注册）、写路径命中引擎代码目录、
  `rm -rf` / `git push --force` / `sudo` 等高危命令模式（正则注册表，settings 可增）
- 任何档位弹卡；"允许一次"也仅本次

### 分级默认（risk 推断）
- 内置工具表：显式标注（terminal/execute_code/process=L2；express_to_human/
  send_chat_message/feishu/web=L3；register_*/subagent=L4；其余 L0/L1）
- 自注册工具：一律 L4（模型注册的工具不可信为低危）

## 测试策略

- 单测：路径归一化（`..`/symlink/绝对相对）、白名单边界、profile 生成、决策状态机
- 沙箱 E2E（macOS 本地）：terminal 内 `touch` 工作区外 → EPERM；工作区内 → 成功
- 授权卡 E2E：询问档弹卡 → deny → agent 收到取消并继续对话
- 回归：现有全量测试不破

## 里程碑

- M1：守卫模块 + 路径白名单 + 分级标注（应用层硬墙）
- M2：授权卡全链（WS 下行/前端卡片/决策回传/持久化）
- M3：seatbelt 沙箱 + 永不自动名单
- M4：设置 UI + 审计 + 全量验收
