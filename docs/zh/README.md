# MnemoSeed Local

**让 coding agent 换了会话，也能接着做。**

MnemoSeed Local 是 [MnemoSeed](https://mnemoseed.tech) 免费提供的开源社区版，
采用 [MIT 许可](../../LICENSE)。想体验 MnemoSeed 的记忆流程，可以从这里开始：
记录一次 coding session 里发生过什么，在再次开工时召回相关上下文，也能在 Web 控制台
查看已保存的记忆。

## 现在可以用什么

- **接续工作**：捕获会话，在后续会话召回相关决定、偏好和过去的工作。可以主动保存、
  置顶记忆，并查看召回内容的来源。
- **连接编码工具**：支持 OpenCode 2.x、Claude Code、ZCode 和 Codex CLI 的宿主适配。
  Claude Desktop 可以通过 MCP 调用记忆工具，但没有自动捕获 hook。
  Codex CLI 的 hook 需要进行信任审核，Codex Desktop app-server 模式尚未验证。
- **按需整理记忆**：捕获和召回不需要绑定聊天模型。Dream 可在显式配置模型后提取
  结构化事实；当前还不能从错误里自动提炼可复用的经验教训。

社区版在一台机器上供一位用户使用，无需 MnemoSeed 账号。标题里的 Local 描述的是
这一版的运行方式。MnemoSeed 的长期方向是让有用的 Agent 记忆能跨会话、工具与运行环境延续。
托管云服务将作为独立产品推出；当前仓库不提供该服务或多设备同步。
整体产品方向见 [MnemoSeed 官网](https://mnemoseed.tech)。

## 开始使用

从 [源码安装](../guide.md#install-from-source)，然后
[连接一个宿主并验证捕获和召回](../guide.md#host-setup)。
默认安装不会安装或启动 Ollama；只有要用 Dream 时，才需要
[配置模型](../guide.md#dream-model-setup)。
如需手动触发，可运行 `mnemoseed-local dream once`。

已保存的会话可能含有明文敏感信息，当前版本不保证静态加密。若你配置远端 Dream 模型，
发送给该端点的记忆内容会离开本机。导入历史会话不会自动脱敏，
请先看[历史会话导入说明](../guide.md#import-historical-sessions)。

## 最近的开发进展

- 检索支持用部分语义线索处理不同问法，并在分配召回预算前合并字节相同的片段。
- 超过剩余召回预算的长条目不再被丢弃，而是交付截断前缀并标注 `truncated` 及原始/交付 token 数；存储原文与 provenance 不变。仅当条目无法整条交付、需要截断且剩余预算低于最小交付下限（32 token）时，该条目才会被跳过并计入 `dropped_count`；能整条放下的条目仍会被交付，后续更短条目也可被交付。
- 强化写入移到有上限的后台队列，减少召回返回前的工作。
- 维护者可以用评测工具追踪有来源的探针在哪个召回阶段落空，并将「已提供记忆」与
  「有记忆被使用的证据」分开记录。这些工具不代表所有任务的召回效果均已验证。
- 安装时选择存储后端与内核片段压缩已有设计稿，尚未交付；多会话相互感知仍是研究项。

当前能力与限制见[技术指南](../guide.md#status)；早期范围与设计记录见 [MVP.md](MVP.md)。
