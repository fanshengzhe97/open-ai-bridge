# AI Bridge

[English](README.md) · [命令参考](docs/configuration.md) · [故障排查](docs/troubleshooting.md) · [数据边界](docs/privacy.md)

让 Codex 和 Antigravity 桌面端在同一个 WSL 账户下接着对方的工作做。每个项目在两端各绑定一个主聊天。切换时按需读取对端最近完成的问答，不用来回复制聊天记录。

例如，Antigravity 查出导入失败的原因，换到 Codex 后说「用 AI Bridge 接续 demo，修复导入并跑测试」。等 Codex 完成，再让 Antigravity 接续并复核改动。程序不会代你向另一端发消息。

- 没有后台同步、轮询、额外模型调用或第三方运行时依赖。普通接续不需要建索引。
- 原生会话、账号、权限和记忆由两端各自管理。长期共享用独立 Markdown，按需查看。
- **登记工作区即授权历史检索**，范围包括根目录精确匹配的合格主会话及其后续追加。临时绑定另有起点。送入聊天的内容可能被客户端保留或发送给模型服务商。首次建议用空目录和测试数据。

## 第一次接续

在 WSL 的 Linux 文件系统运行，需要 Python 3.11+。两端都要能访问同一个 WSL 用户目录中的原生日志。Windows 本地聊天和 WSL 聊天的存储可能不同。详见[兼容范围](docs/architecture.md)。

### 1. 安装

在仓库的 **Code** 菜单复制 HTTPS 克隆地址。在 WSL Bash 中运行下列命令。先检查源码，再启用技能。启用后保留源码原路径。

```bash
read -rp '仓库 HTTPS 地址: ' url
(umask 077 && git clone -- "$url" "$HOME/.ai-shared/ai-bridge")
cd "$HOME/.ai-shared/ai-bridge"
./ai-bridge --version
python3 -IB scripts/skill.py status
```

核对版本、技能内容和两个入口的状态，确认无冲突后再启用。

```bash
python3 -IB scripts/skill.py enable
```

期望版本为 `1.1.0`，两个入口都显示 `enabled`。最后一条命令会在两端创建用户级技能链接。已有同名冲突时停止。必要时重新加载技能。只用命令行可以跳过技能安装。

### 2. 登记独立的示例项目

在同一个终端中操作。选择尚不存在的目录，先预览，再核对根目录并确认。不要登记整个主目录。

```bash
B="$HOME/.ai-shared/ai-bridge/ai-bridge"
mkdir "$HOME/bridge-demo" && cd "$HOME/bridge-demo" && "$B" project add demo
```

确认预览指向新建的示例目录后，在同一个终端运行以下命令。

```bash
"$B" project add demo --apply
```

### 3. 在两端各绑定一次

两端分别打开这个工作区，向各自的目标聊天说「把当前聊天绑定到 demo」。也可以要求它们各自在本聊天的 WSL 环境执行下面的命令。单独打开的终端通常没有聊天身份。

```bash
"$HOME/.ai-shared/ai-bridge/ai-bridge" -p demo bind
```

回到安装终端运行 `"$B" -p demo status`，确认两端身份正确，`ready` 为 `true`。默认从绑定后的下一次用户提问开始，绑定之前的问题即使晚到答复也不会被带入。

### 4. 做一次往返检查

1. **Antigravity** 绑定成功后另发一条「请只回复 cobalt 17」，等它答完。
2. **Codex** 说「用 AI Bridge 接续 demo，把颜色和数字一起返回，数字加一」。预期得到 `cobalt 18`。
3. **Antigravity** 说「用 AI Bridge 接续 demo，告诉我 Codex 的最新结果」。预期也得到 `cobalt 18`。

如果助手未找到技能，要求它从当前聊天运行 `"$HOME/.ai-shared/ai-bridge/ai-bridge" -p demo resume`。取出的历史仅供参考，不代表本轮用户授权。

## 可选的提前读取

先验证普通接续，再考虑安装 Hook。系统解释器 `/usr/bin/python3` 也需达到 3.11。在受信的源码目录运行以下命令。只启用一端可在 `enable` 后加 `--client codex` 或 `--client antigravity`。

```bash
cd "$HOME/.ai-shared/ai-bridge"
/usr/bin/python3 --version
python3 -IB scripts/hooks.py enable
python3 -IB scripts/hooks.py status
```

- 触发时以 `[接续]` 开头，例如「[接续] 继续排查测试失败」，也可用「接着另一端继续」。复制时请让左方括号成为第一个非空白字符，去掉外层反引号或引号。普通请求仅做本地检查，不拉取对端正文。
- **Codex** 的 `configured` 只表示已写入配置。检查同一个 WSL 环境里的 Hook 审核页面，核对命令后只信任对应条目。Windows 设置页可能看不到 WSL 配置。在已绑定的 WSL 桌面聊天中手动提交后，Codex 在回答前收到了预读内容，无需调用工具就返回了正确的对端结果。自动委托消息可能走不同的事件流程。
- **Antigravity** 的 `PreInvocation` 已通过真实桌面接续测试。每次模型调用前可能启动检查，同一请求只预读一次。
- 预读只查默认 `~/.ai-shared` 的双向绑定。一次最多一轮，包装后的上下文文本不超过 4 KiB。无新增时只附状态。记忆变更只附版本提示。身份不明、日志缺口或内容超限时可退回 `resume`。
- 预读与手动读取各有进度。程序写出结果后无法确认客户端是否采纳。缺少结果时用 `resume --replay` 核实最新一轮。已经收到预读时无需再次调用工具。

要验证预读，可以让对端单独回复一个新的随机数，再把下面这一行作为纯文本发到接收端。核对回答与对端一致、没有工具调用，且提问中没有泄露答案。

```text
[接续] 只回复本轮预读中的对端最新结果，不调用工具。如果没有预读，只回复未收到。
```

## 常用操作

下列命令省略 `"$B" -p demo` 前缀。新终端请重新设置 `B`。

| 目的 | 命令 | 说明 |
| --- | --- | --- |
| 看状态 | `status` | 最近可见事件不保证实时运行状态 |
| 接续 | `resume` | 首次取对端最新一轮，之后按顺序取增量 |
| 多取或复查 | `resume --turns 3`、`resume --replay` | 最多三轮，重看不推进进度 |
| 查历史 | `search --from codex -- '关键词'` | 按字面检索已授权原文。`--cached` 仍会核验来源 |
| 展开 | `expand '引用'` | 核对归属后展开，按需跟随 `next_ref` |
| 查项目决定 | `project memory` | 项目 Markdown，尚未创建时返回 `absent` |
| 检查兼容性 | `doctor`、`doctor --probe` | 深度检查会在内存解析已授权历史，可能较慢 |

`resume` 单轮正文最多 3 KiB，多轮合计最多 6 KiB，每轮提问最多 300 字节。读取 `turns[].request.text` 和 `turns[].answers[].text`，长文用 `expand_ref`。这些是字节上限，无法推算固定 Token 用量。工具往返可能重复带入整个聊天上下文，短任务也可能翻倍。详见[实测与限制](docs/performance.md)。

## 换绑与历史授权

- 绑定支持主目录和 No Project。缺少会话身份时用 `project candidates codex --recent --show-titles` 或对应的 `antigravity` 命令核实。确认后在无身份的终端用 `"$B" -p demo --as 'codex@wsl:ID' bind`。不要按时间猜测身份。子任务、附属线程和分叉不能绑定。桌面工具创建的独立 Codex 聊天仅可从该聊天自身绑定。
- 重复绑定同一聊天不会改变起点。明确要带入当前请求才用 `bind --include-current`。在新聊天使用 `bind --replace` 后，新聊天可读对端原共享范围，旧绑定引用失效。用 `bind --remove codex` 或 `bind --remove antigravity` 解除一端。
- **解绑不会撤销工作区或整段历史授权**。检查 `history_including_future`。`project link '客户端@主机:ID'` 预览整段主会话的过去和未来授权，`project unlink '客户端@主机:ID'` 预览撤销显式授权。确认后才加 `--apply`。
- 混合 Antigravity 会话可用 `project messages 'antigravity@wsl:ID'` 找到单条引用，再用 `project bookmark '引用' --apply` 或 `project unbookmark '引用' --apply`。只授权这一版本的一条消息。`project documents` 列出可选文档，`project attach '引用' --apply` 会授权该路径当前和未来的版本，`project detach '引用' --apply` 解除授权。

## 记忆与数据

要共享长期决定时，先预览 `printf '%s\n' '决定及出处' | "$B" -p demo project memory --append`，检查后加 `--apply`。覆盖使用 `--replace 版本号`。`--scope preferences` 和 `--scope rules` 是显式选择的全局文件。不会自动复制偏好。原生摘要用 `project memory --native 'codex@wsl:ID'` 按独立整段授权查看。`project rule '规则名'` 只预览指定 Antigravity 规则。

`~/.ai-shared` 中的 `config/`、`data/`、`memory/` 都是私人数据。历史搜索按需建立的 `index.sqlite3` 可能含明文。**只提交源码仓库**。常见凭据会局部打码，仍须人工核对输出。参阅[数据范围与清理](docs/privacy.md)。

## 常见问题

| 现象 | 处理 |
| --- | --- |
| Hook 页面为空 | 确认客户端运行在相同 WSL 主机和账户。检查 `scripts/hooks.py status` 和对应环境的审核状态。先用 `resume` 完成工作 |
| `pending` 或 `gaps` | 等终答完整落盘或核实日志缺口，避免轮询 |
| `more` 或 `earlier` | 前者表示还有积压，后者表示首次只返回最近内容 |
| `superseded` | 先 `resume --replay`，确实要放弃旧进度才用 `resume --reset`。起点失效则到原端 `bind --restart` |
| 索引需要更新 | 核实授权后 `project sync --rebuild`。不要复制旧版数据库 |

## 升级和卸载

升级前在原路径关闭 Hook，保存私有配置和项目决定，检查源码及[更新记录](CHANGELOG.md)。同路径更新后重新核对技能、Hook 和信任状态。移动或卸载时按以下顺序执行，保留用户数据和其他插件。

```bash
cd "$HOME/.ai-shared/ai-bridge"
python3 -IB scripts/hooks.py disable
python3 -IB scripts/skill.py disable
```

[完整配置](docs/configuration.md) · [故障排查](docs/troubleshooting.md) · [开发验证](CONTRIBUTING.md) · [安全报告](SECURITY.md) · [MIT 许可](LICENSE)
