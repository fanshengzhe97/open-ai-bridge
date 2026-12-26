# AI Bridge

[English](README.md) · [双端使用指南](docs/usage.zh-CN.md) · [派工指南](docs/dispatch.zh-CN.md) · [数据与隐私](docs/privacy.md) · [升级与回退](docs/configuration.md#upgrade-and-rollback)

**接手、回查、委派** · Continue, Recall, Delegate · v2.0.0

在同一台电脑上用 Codex 和 Antigravity 做一个项目。两边各自工作，需要时再接手对方的进展、核对当时的原话，或请 Codex 独立完成一项任务。

![合成示例。用 #tb 接手进展，回查原话，再委派独立审查。](docs/assets/bridge-demo.gif)

| 想做什么 | 可以这样试 |
| --- | --- |
| **接手** | 等 Antigravity 查清测试失败的原因，在 Codex 发 `#tb 解释一下对端建议的修复办法。` 两个方向分别记录进度。 |
| **回查** | 问「当时为什么删掉了重试？查一下配对聊天，给我原话和出处。」检索和展开引用都不会推进同步进度。 |
| **委派** | 在 Antigravity 说「用 Codex Dispatch 只读审查这份补丁，给出文件和行号。」它会用你的 Codex 账户启动独立任务，无需绑定聊天。 |

接手与回查按需读取本机记录。普通消息不会触发 Hook 查询对端。**Dispatch 会调用模型，消耗额度或产生费用。** 安装技能不会启动任务。同步和委派都不会唤醒已有桌面聊天。

## 安装

本版主要面向 WSL/Linux，macOS 支持仍处于实验阶段。请使用同一受信任的本机账户，准备 Bash、Git 和 Python 3.11+。在 Linux 上按默认方式安装 Hook 前，确认 `/usr/bin/python3` 至少为 3.11。配对要求两个客户端的本地记录位于同一用户主目录下。参见[平台支持和测试范围](docs/architecture.md#compatibility)。

**已有旧版本时，先[备份并核对绑定格式](docs/configuration.md#upgrade-and-rollback)。** 从 1.1.0 升级时，需将旧绑定和对应的项目配置移出活动目录，离线归档后再明确选择范围，在两端重新绑定。

**源码包安装**请先核对校验和，跳过克隆命令。将源码包里的 `ai-bridge-2.0.0/` 解压到私有目录。下文假设把它改名并放在 `$HOME/.ai-shared/ai-bridge`。如果该位置已有人使用，不要覆盖或合并目录。改用一个新目录，并在所有命令中替换成实际路径，包括聊天中的绑定和委派命令。

优先选用能保留执行权限的 `.tar.gz`。如果使用 ZIP，在空的私有目录中只放入已校验的安装包。Python 解压 ZIP 会丢失执行权限。先运行第一行，检查解压后的文件，再运行第二行恢复三个入口的执行权限。

```bash
(umask 077 && python3 -m zipfile -e ai-bridge-2.0.0.zip .)
(cd ai-bridge-2.0.0 && chmod u+x ai-bridge install.sh scripts/dispatch.py)
```

**从 GitHub 安装**，仅在目标目录空闲时克隆对应发布标签。

```bash
(umask 077 && git clone --branch v2.0.0 --single-branch \
  https://github.com/fanshengzhe97/open-ai-bridge.git "$HOME/.ai-shared/ai-bridge")
```

两种方式都要先检查源码，再进入刚核对的目录确认版本。

```bash
cd "$HOME/.ai-shared/ai-bridge" && ./ai-bridge --version
```

确认版本为 `2.0.0`。按需选择下面**一种**安装方式，安装后保留源码目录。

| 命令 | 安装内容 |
| --- | --- |
| `./install.sh` | 两端的 Bridge 技能和提示词 Hook，另为 Antigravity 安装 Dispatch 技能 |
| `./install.sh --no-dispatch` | 仅安装两端的 Bridge 技能和 Hook |
| `./install.sh --dispatch-only` | 仅安装 Antigravity 的 Dispatch 技能。可跳过配对，直接看[派工指南](docs/dispatch.zh-CN.md)。 |

运行 `./install.sh --status`，已安装的技能应显示 `enabled`，Hook 应显示 `configured`。还需在各客户端分别核对 [Hook 信任状态](docs/configuration.md#optional-hooks)。Hook 以你的用户身份执行，请核对命令后再信任，随后重新加载客户端。安装 Bridge 时可加 `--no-hooks` 跳过 Hook。

移动源码目录前，先执行 `./install.sh --uninstall` 移除集成并保留数据。单独安装 Python wheel 只提供 Bridge 命令行入口。[按模式安装与卸载](docs/configuration.md#installation-modes)

## 第一次接手

1. 两端各开一个**全新的主聊天**。请两边的助手分别在自己的聊天内执行以下命令。独立终端通常拿不到聊天身份。

   ```bash
   "$HOME/.ai-shared/ai-bridge/ai-bridge" bind demo --future-only
   ```

   两端用同一个未占用的项目名。第一次绑定自动创建项目，不附加目录授权。查看 `next_step`，再到源码目录执行 `./ai-bridge -p demo status`，确认 `ready: true`。
2. 请 Antigravity 回复 `cobalt 17`，等待回答完成。
3. 在 Codex 发 `#tb 把对端最新结果里的数字加一，保留单词。` 预期得到 `cobalt 18`。没装 Hook 时改发下面这一整条。另发普通请求可能只读不确认，下次还会收到同一批内容。

   `#tb 执行一次 "$HOME/.ai-shared/ai-bridge/ai-bridge" -p demo resume，把对端最新结果里的数字加一，保留单词。成功时如有确认标记，在终答末尾另起一段原样附上。`

只在接收端发口令。中途打断后可再次发 `#tb`。用 `#tb 重读` 回看上次确认接收的一批内容，用 `#tb 补读` 继续读省略部分。[更多例子](docs/usage.zh-CN.md) · [缺少预读或聊天身份](docs/troubleshooting.md)

## 数据流向

![同步与回查读取本机聊天记录，委派则启动独立的 Codex 任务并返回报告。](docs/assets/flow.zh-CN.svg)

## 选好共享范围

- 示例只通过新绑定共享后续问答。**首次直接用 `bind demo` 时，默认范围更大。** 对符合条件的聊天，它会开放过去与未来可见主聊天记录的检索、回看和导出，允许按需查各级可核验的子任务，并为首次同步选取最近最多五轮。加 `--no-workers` 关闭子任务检索，加 `--backfill 0` 跳过回填。重复绑定保留原有起点。[绑定选项](docs/configuration.md#bind-and-resume)
- 按上面的方式配对后，可让接收端助手在源码目录执行 `./ai-bridge -p demo recover peer` 回看配对后可见的问答，不改变同步进度。
- 已授权完整历史时，可用 `search --peer -- '重试'` 查对端，用 `expand REF` 核对原文。独立的工作区或聊天授权在 `--future-only` 下仍可能生效。明确扩大查询范围时也可能查到未绑定的主聊天。`[独立]` 能让整轮问答跳过同步和回看，但已有整段授权仍允许索引检索和导出。
- 检索和导出可在本地建立明文 SQLite 索引。客户端可能保存节选并发送给模型服务商。脱敏可能遗漏敏感信息。引文只供核对，不能当作当前操作授权。[隐私与清理](docs/privacy.md) · [资源开销](docs/performance.md)

## 委派独立任务

Dispatch 需要兼容的本地 `codex app-server` 和文件形式的 Codex 凭据。默认给执行任务的 Codex 使用只读沙箱，关闭工具联网、网页搜索和子任务。模型请求仍会发送给服务商。派工程序会在本地保存任务记录和报告。调用端可通过命令完成事件取得结果。客户端中断后，请先查已保存的状态再决定是否续跑。退出码为零只代表本次执行结束，验收时还要看结论与证据。

可写任务中，相对路径的交付文件保存在本次尝试私有的 `artifacts/` 目录。使用工作区外的绝对交付路径时，需要用 `--writable-root DIR` 显式授权对应目录。

[派工、控制与恢复](docs/dispatch.zh-CN.md) · [配置与命令](docs/configuration.md) · [工作原理](docs/architecture.md) · [安全报告](SECURITY.md) · [参与贡献](CONTRIBUTING.md) · [变更记录](CHANGELOG.md) · [MIT 许可证](LICENSE)
