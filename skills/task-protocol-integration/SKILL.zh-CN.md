# 接入任务交互协议

[English · Skill 入口](SKILL.md) · 简体中文

`task-protocol-integration` 用于将任务交互协议 1.0 或 1.1 草案接入任务服务、应用或 Agent 客户端。适用于将现有分配映射到可移植定义、实现待办与成果交接，或通过宿主的真实接口验证协议符合性的工作。

在要接入协议的应用中工作，用用户的语言回复。先定位同版本的协议仓库。在随仓库分发的目录结构中，从本 Skill 的**真实目录**向上两级就是仓库根目录，遇到符号链接先解析实际位置。如果只复制了 Skill 文件夹，使用工作区中同版本的协议仓库，或从官方仓库获取对应版本。按任务和宿主选定的协议版本选择 Schema 和样例。1.0 Schema 在仓库根目录，1.1 草案 Schema 在 `versions/1.1/`。[协议仓库](https://github.com/alcheme-labs/task-interaction-protocol) · [协议总览](../../README.zh-CN.md)

## 找到一次真实交接的责任方

从用户入口跟到读取最终成果的人或 Agent，找到实际的分配、认证上下文、任务服务、持久化成果与读取接口。根据用户请求确定接入位置。

- **调用已有服务。** 先用 `describeTaskProtocol` 选择双方支持的版本，再按该版本发现获权操作、能力和目录。1.0 发现应答可列出版本 1.1，操作列表仍使用 1.0 词汇。将应用使用的传输方式或 Agent 工具映射到已有服务，读取该服务的操作回执和视图。任务进度由该服务维护。
- **实现任务服务。** 找到现有定义发布方、分配存储、事务边界、内容所有者和受信来源适配器，在现有责任方上扩展。只有内核安装后继。宿主自行选择传输和存储方式。详细设计第 6 节给出一个实际宿主的映射方案。[存储与接入](../../docs/任务系统协议与运行边界_详细设计.md#storage)

## 接通协议操作

1. 每份独立提交的成果或决定对应一个活动，填写一个责任角色和一个子目标。明确映射输入、输出、检查和出口。用户要求由不同的人负责时声明 `distinctRoles`，启动时核对别名背后的实际主体。候选判定用检查，等待受信来源的事实用等待，通知用 `after`。同时校验定义和目标宿主的实际能力。缺少能力时指出受影响的路径并保留原要求。[1.0 复核定义样例](../../review.task.json) · [1.0 定义 Schema](../../definition.schema.json) · [1.1 草案定义 Schema](../../versions/1.1/definition.schema.json)
2. 分清登记与派发。`validateDefinition` 通过后，获登记授权的 `publishDefinition` 使用预期基线和稳定请求号。用 `readDefinition` 按回执中的精确修订读回并核对完整正文。只要求登记时，到读回即完成。启动需要已要求且获授权的分配、固定修订、角色绑定和输入。用实际绑定的首位执行者身份读取 `getWork`。外部来源身份从宿主受信配置和认证中绑定。[启动与绑定](../../docs/任务系统协议与运行边界_详细设计.md#activation)
3. 沿用协议消息封套，包含 `protocolVersion`、`op`，以及 `params`、`result`、`error` 中的一项。调用 `submitResult` 时携带当前的 `workId`、`round`、`expectedViewSeq`、`requestId` 和声明过的输出。调用者身份从认证上下文取得。遵循 `allowedActions`、输入可选性及本主体实际能读的资料版本。收到 `pending` 表示原尝试已经持久接管，内核继续处理。拒绝可在原轮补正。退回则根据指定成果与可改范围开新轮。[1.0 消息](../../messages.schema.json) · [1.1 草案消息](../../versions/1.1/messages.schema.json) · [待办与资料](../../docs/任务系统协议与运行边界_详细设计.md#work-view)
4. 在服务边界，`accept` 原子提交正式成果、交接、唯一后继与回执。匹配的 `signal` 触发 `resume`，以同样的事务保证消费指定等待并安装一个后继。按等待类型核验来源、对象、关联请求及版本或游标。来源只读自己的回执。响应不明时，在当前授权下，用**原键和原载荷**查回或重投。外部写入结果未明时，按提供方的原请求号核实。终态可读回最终交付 `finalResultId` 和结束决定 `decisionResultId`。[交接事务](../../docs/任务系统协议与运行边界_详细设计.md#transitions) · [等待与恢复](../../docs/任务系统协议与运行边界_详细设计.md#external)

## 按 1.1 草案交接一条共同记录

1. 在 `sharedContext` 中声明共用哪些内容、如何确定范围、每项活动可读写什么。在负责办结的路由上声明 `settle`。先发现实例内的 `sharedContext` 能力，跨实例绑定另需 `sharedContext.crossInstance`，外部回执办结另需 `sharedContext.externalSettlement`。以实际派工、获准用途和当前权限确定每项授权。必需资料暂时读不到时，沿定义的恢复路径处理，再提交依赖它的成果。[共同上下文规则](../../docs/共同上下文.md)
2. 以首位执行者打开 `getWork`。如果 `allowedActions` 提供 `registerContext`，从 `context.actions` 选择可登记的项。提交业务键、内容及需要的依据，携带待办标识、轮次、视图序号和稳定请求号。运行时确定范围并返回精确版本引用。把引用经活动输出和交接映射送进下一项活动的输入。接手人从**自己的待办**取得这条引用。[可运行的交接样例](../../examples/1.1/shared-context.task.json)
3. 需要围绕同一事项来回返修时，在首次交接把事项引用固定为必需输入，后续用 `"with":{"item":"in.item"}` 传递它。退回新轮继承该输入。以返修者身份打开待办，从 `work.rework` 读取退回理由和可改字段，按 `base` 从 `materials.results` 取原成果，再核对当前事项和固定依据。[共同上下文返修规则](../../docs/共同上下文.md#shared-context-rework)
4. 分配的事项有新版时，核对获准的当前版本，用办结路由规定的 `versionFrom` 输出提交同一事项的精确新版，原输入保持固定。修改共享值要比较预期版本。选中的路由在接纳时或匹配外部权威成功回执后办结一次。从接收人入口读回精确交付和获准的上下文。写回原件发生冲突时保留各稿，批准绑定到确切的合并稿及基准版本。[宿主验收用例](../../docs/任务系统协议与运行边界_详细设计.md#shared-context-tests)

## 验证接入结果

只要求登记时，以获权身份按精确修订读回完整定义。对比解释端时，按本地示例演练 1.0 和 1.1。用 `author.py describe` 查询本地 1.0 能力，用 `author.py describe --protocol-version 1.1` 查询草案版本的能力。分别校验并发布两个样例到 SQLite。在新进程按回执中的修订取回定义，把取回的正文及对应向量交给 `replay.py` 和 `replay.mjs`，对比完整轨迹。这项演练由夹具提供身份，并在内存中按顺序执行。[可执行命令](../../README.zh-CN.md#local-walkthrough) · [1.0 向量](../../conformance.json) · [1.1 向量](../../examples/1.1/conformance.json)

从接入系统的真实入口验证用户要的每项能力。以复核队列为例，撰写者读首份待办并提交，复核者读取新待办并附理由退回。撰写者在新会话打开返修待办，按读到的退回理由和原成果修订，再由复核者采纳。重启宿主，以获权读者身份读取最终采用的版本和结束决定。若仅要求登记，验收精确修订在重启后可读回，且派发数为零。覆盖适用的例外场景，包括丢响应后重放、同键换内容、撤权，以及并发提交或信号只产生一次交接。报告实际运行的路径和从其责任方读回的结果。[核心宿主验收](../../docs/任务系统协议与运行边界_详细设计.md#tests) · [共同上下文、原件回写与 DS-Bot 验收](../../docs/任务系统协议与运行边界_详细设计.md#shared-context-tests)

## 可选配套协议

- **开发独立服务时**，ServiceSeed（原名 ServerAgent）约定 Agent 如何在明确的服务契约和权限下创建、连接与维护服务。[ServiceSeed](https://github.com/alcheme-labs/ServiceSeed)
- **接入用户自有 Agent 时**，Agent Bridge Spec（`local-agent-bridge`）覆盖应用和 Agent 的连接与授权。任务操作交给任务服务，成果接纳、交接与回执由该服务负责。[Agent Bridge Spec](https://github.com/alcheme-labs/agent-bridge-spec)
