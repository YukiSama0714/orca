# 配置 Gemini 和 Opus 严格独立出稿

在 Orca_plus 的 AI Infra 页面选择严格双方案。协调器会在基线设计和开发设计开始前分别验证作者环境，派发两个新的原生 Worker。研究、综合、审核和实验仍按既有流程运行。SSH 实验主机和两位方案作者的 SSH 账户分别配置。

## 准备两个原生作者环境

1. 在同一台 Linux 或 macOS 主机上准备两个独立、无管理员权限的账户。两者使用相同的内核、挂载和用户命名空间，分别拥有自己的 home、模型登录、Orca 用户数据目录、服务进程、Unix socket 和注册工作区。home、工作区和 Orca 用户数据目录应是归各自所有的物理目录，权限为 0700，后两者均位于各自 home 下且互不嵌套。
2. 各自启动一个支持原生结构化聊天的 Orca，启用本次选定的 provider 和模型。在每个 profile 注册其私有目录为本机工作区，再用该工作区内的协调终端创建专用原生 Run。保留终端、Run 和 runtime 进程。用该账户的同一 CLI 运行 `orca worktree show --worktree id:<workspaceId> --json`，确认 `result.worktree.path`、`hostId` 和 `address.environment` 分别是私有路径、`local` 和 `local`。用 `orca orchestration run-current --from <terminal> --full --json` 核对 Run。
3. 在每个专用 Run 的收件箱准备一条非敏感、正文互不相同的试读消息。用 `orca orchestration inbox --terminal run:<runId> --full --json` 取得原始消息的 `id` 和 `body`。SHA-256 按正文的 UTF-8 原始字节计算。将两位作者都能登录的服务账号、共享模型对话、共享网络目录、组授权、免密 sudo、容器管理权限和跨账户配对从这两个专用环境中移除。协调器的配置、私钥、Run 归档与项目任务镜像应只归协调器所有。
4. 在协调器的 OpenSSH 配置中分别建立两个 host 别名，并按各自主机密钥核验指纹。配置端口、密钥和跳板后，用批处理登录分别确认 `python3`（3.9 或更高版本）以及配置的 Orca CLI 绝对路径可用。脚本通过参数数组调用 CLI，直接连接指定 profile 的本机服务，每条 SSH 连接都会禁用 agent 转发。

## 配置文件

将以下 JSON 保存到当前 Orca_plus profile 的 `ai-infra/strict-pair.json`，文件权限设为 0600。替换所有示例值。macOS 打包版采用默认本地档案时，文件的完整位置是 `~/Library/Application Support/orca-plus/profiles/local-default/ai-infra/strict-pair.json`。使用其他档案时，以该档案的 `profileDirectory` 为起点，放进 `ai-infra/strict-pair.json`。实验 SSH 目标仍在创建 Run 的页面中选。作者模型中的 Opus provider 沿用该页面批准的选择。

```json
{
  "version": 1,
  "gemini": {
    "destination": "infra-gemini",
    "workdir": "/home/gemini/author-work",
    "profile": "/home/gemini/orca-data",
    "workspaceId": "<Gemini 工作区的原始 id>",
    "runId": "<Gemini 的原生 run_id>",
    "terminal": "<创建该 Run 的原生终端 handle>",
    "launcher": "/opt/orca/bin/orca",
    "canaryMessageId": "<Gemini 收件箱的消息 id>",
    "canaryBodySha256": "<Gemini 正文 SHA-256 的 64 个小写十六进制字符>"
  },
  "opus": {
    "destination": "infra-opus",
    "workdir": "/home/opus/author-work",
    "profile": "/home/opus/orca-data",
    "workspaceId": "<Opus 工作区的原始 id>",
    "runId": "<Opus 的原生 run_id>",
    "terminal": "<创建该 Run 的原生终端 handle>",
    "launcher": "/opt/orca/bin/orca",
    "canaryMessageId": "<Opus 收件箱的消息 id>",
    "canaryBodySha256": "<Opus 正文 SHA-256 的 64 个小写十六进制字符>"
  }
}
```

## 放行、封存与退回

- 首次放行前，协调器核验每个账户能读回本轮的随机文件标记和已知 Orca 消息，并确认当前 Run、工作区、进程和 socket 的归属。随后让每个账户分别尝试打开对方的文件标记、运行时元数据、socket 和原生收件箱。四项都必须返回明确的操作系统权限拒绝。用自己的服务查询对方 Run 的收件箱还须返回原生 `run_not_found`。网络失败、路径缺失、消息未找到和可读的 socket 会阻断严格模式。按页面提示重试、改用普通双方案、改用单方案或停止。
- 正式任务和补件仅向已核验的工作区投递。两名首稿作者使用相同的输入字节；每人另有自己的任务身份和私有输出目录。助手把报告、交接及证据清单写入 `out/`，补充证据放在 `out/proof/` 并列入清单。控制器按摘要传输这些文件，双份回执齐全后再发布。每次正式派工及取回完成稿前都会重验隔离；账户、Run、进程身份、socket、标记或权限变化会中止继续使用本次证明。
- 原作者技术退回使用同一 SSH 账户、同一个原生 Run 和同一结构化会话。新的 Task 和 Dispatch 必须指向上一 Dispatch，并有属于该次任务的原生完成消息。同一任务重试复用其原生 request ID。

以上检查覆盖所配置的工作目录、profile、Unix socket 和原生消息路径。机器管理员、外部聊天共享、凭据共享，以及工作目录之外人为建立的通信通道由部署方控制。
