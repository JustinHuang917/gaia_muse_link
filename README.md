# Gaia Muse Link

将 Muse 接成 Gaia 的多工具执行节点。独立 Python 项目，只连接 channel-server；不加入聊天 agent 列表，不依赖 Data Connections、artifacts 或 RESOURCE 服务。

向 Muse 说：

> 帮我用 gaia_muse_link 把 Gaia 接入你：https://github.com/JustinHuang917/gaia_muse_link.git

Muse 按 [AGENTS.md](AGENTS.md) 安装、配对、托管 Connector、注册 hook 并检查结果。运行环境须提供 Python 3.11+、POSIX、出站 HTTPS/WSS，以及 Muse 的持久进程、hook/wake、文件与命令执行能力；不能承诺任意 Muse 环境都有这些管理 API。

## 不再手动传长期密钥

1. 在 Gaia Admin 创建 kind=muse 的工具执行节点。
2. 填 channel-server 根地址与凭据有效天数，点击“生成一次性配对码”。页面给出可复制到 Muse 主对话的信息：地址、tenant_id、executor_id 和配对码。
3. Muse 用 `pair` 向该 channel-server 兑换密钥，直接保存本机 `.env`（600 权限）。聊天和 Admin 都不显示长期密钥，不需要打开终端编辑它。
4. Muse 发布候选工具目录后，在 Admin 核对摘要、schema，选择并批准向租户内所有 agent 开放的工具。配对码只授权接入，不代替工具审批。

配对码 10 分钟有效，16 位随机 Base32 字符，数据库只存哈希；绑定指定租户/节点，一次成功即作废。重新生成使旧码失效，节点编辑/撤销也使待兑换码失效。兑换成功时轮换旧密钥并 fencing 旧连接；仅生成码不打断已有连接。凭据有效期由 Admin 决定，不由 Muse 自填。

配对码是短时接入凭证，只发给可信 Muse 主对话，不保存在长期记忆或日志。服务端地址也必须可信，防止把码交给冒充服务。此流程借鉴设备配对的短时凭证模式，不冒充标准 OAuth Device Flow。

## 安装与命令

```bash
git clone https://github.com/JustinHuang917/gaia_muse_link.git
cd gaia_muse_link
./setup.sh

# 配对码只从 stdin 读；终端直接运行会隐藏输入。
.venv/bin/python -m muse_link pair \
  --server https://your-channel-server --tenant YOUR_TENANT --executor YOUR_EXECUTOR

# 查看脱敏状态；不读取/展示 .env 原文
.venv/bin/python -m muse_link doctor
.venv/bin/python -m muse_link tools --all
# 只启用本机已验证的能力；先停止 Connector
.venv/bin/python -m muse_link tools --enable assistant_run
.venv/bin/python -m muse_link run
```

安装不自动连接、不自动启用工具。节点身份、密钥及工具配置来自运行目录 `.env`；所有命令支持前置 `--env-file /absolute/.env`，不读取父目录、不用环境变量覆盖节点配置。网络代理与 CA 单独遵循下面的运行环境约定。字段注释见 [.env.example](.env.example)。不要把真实 `.env` 上传聊天、Git 或 issue。

同一节点重配需要停止 Connector/核实 worker 并显式 `pair --replace`；保留本地工具和状态路径。不覆盖不同服务器/节点身份的配置。兑换超时或写盘失败可能已消费码，不自动重试，也不允许重复取回密钥；处理故障后从 Admin 获取新码。

Linux 用户服务可用时，通过 `service-file` 生成不含凭据的 systemd unit，再由 systemctl --user 托管。其他环境使用 Muse 实际提供的持久进程管理。随后通过 Muse 的真实 hook 管理工具，每约 5 秒执行 `muse-hook.sh`，并把 [WORKER.md](WORKER.md) 提供给 worker。Connector 与 hook 两者都要运行。

## 代理与可信 CA

配对、Job 文件 HTTP 和 WSS 共用网络策略，自动采用运行环境的 `HTTPS_PROXY`、`HTTP_PROXY`、`ALL_PROXY` 与 `NO_PROXY`（支持小写，沿用 Requests 的选择和绕过规则）。WSS 按 HTTPS 选择代理，WS 按 HTTP 选择代理；不单独读取 `WS_PROXY` / `WSS_PROXY`，避免配对和长连接走不同出口。HTTP/HTTPS CONNECT 代理由现有 Requests 和 websockets 库处理。SOCKS 代理需要它们各自的可选依赖，当前安装不包含这些依赖。

CA 使用顺序为 `REQUESTS_CA_BUNDLE` → `CURL_CA_BUNDLE` → `SSL_CERT_FILE` → Requests 自带的 CA bundle；HTTP、WSS 以及 HTTPS 代理连接均使用这个信任配置，始终检查证书与目标主机名。受控网络若使用自己的代理 CA，应由运行环境提供可信 CA 文件路径；不会自动信任下载的证书，不使用 `verify=False`。不读取 `.netrc`，避免把节点 Bearer 鉴权替换成其他服务的账号。

环境已经提供代理与 CA 时，无需复制或展示它们的值，也无需先创建 `.env`。配对前运行：

```bash
.venv/bin/python -m muse_link network-check --server https://your-channel-server
```

此命令只向配对路由发送无凭据 GET，预期 HTTP 400；不读取节点 `.env`、不使用/消费配对码、不跟随重定向。仅输出是否可达、状态码和是否使用代理，不显示代理地址、认证信息、证书路径或响应正文。成功只证明 HTTPS 和配对路由可达，WSS 须在启动 Connector 后验收。排障命令不要把 curl 的退出码用管道、`head` 或 `|| echo` 掩盖成成功。

后台 Connector 必须获得与配对进程相同的网络环境。Muse 托管进程使用平台提供的代理/CA；systemd 用户服务不保证继承当前 shell 环境，应通过该环境既有的私密服务配置机制提供这些标准变量，不能把代理密钥写进生成的 unit、命令参数或仓库。没有代理时直连；`NO_PROXY` 命中的地址直连。网络或证书出错时保留错误状态，不自动回退成不校验证书或明文 HTTP。

## 四种工具

| 工具 | 能力与限制 |
| --- | --- |
| assistant_run | 按明确 prompt 完成通用任务，返回回答/产物/限制；可能使用账号级工具，须单独授权 |
| document_analyze | UTF-8 TXT/Markdown/JSON/CSV、文本层 PDF；原文证据与页码校验，不提供 OCR/Office |
| image_analyze | PNG/JPEG/WebP，每图最多 16MP、每任务最多 5 张；必须由实际 Muse 视觉读取，不能凭元数据回答 |
| document_create | Muse 生成内容，Connector 验证并渲染 text/.txt、markdown/.md、json/.json、csv/.csv 文件 |

参数/结果契约在 `muse_link/schemas/`。文档提取最多 50 页/64,000 字符，部分读取须披露；纯文本解析上限 2MiB。PDF 在限时子进程解析，非 macOS 有地址空间限制；macOS 不保证硬内存上限。文件传输每文件最多 100MiB、每任务输入/输出各最多 20 个。

工具目录不等于能力验收，Python 测试/图片格式校验不等于 Muse 模型/视觉成功。真实环境逐项演练，先批准最小工具范围，跑完整任务后再扩大范围；批准后同一租户的所有 agent 均可调用。`tools --enable` 只修改本地候选目录，不能代替 Admin 审批。

## 连接和恢复

独立 `gaia.tool-executor.v2` WS 与 Job HTTP 复用 channel-server 原客户端端口，无 Muse 入站端口。目录精确审批、固定契约任务、JSON Schema 2020-12 与 RFC 8785 JCS；支持数字、本地 schema refs，不读取外部 schema。文件只经该 server 的 Job API。

本地队列版本 4，绑定租户/节点/kind；锁、原子 claim、租约、去重和结果 outbox。结果确认还校验 assignment/digest/revision。重启 running 或租约过期进入 uncertain，禁止自动重做副作用。队列与产物不自动清理，操作详情见 [WORKER.md](WORKER.md)。

任务目录、schema、指令和只读 annotations 不构成 Muse 的 OS/工具权限沙箱；单账号记忆也不按任务隔离。不要混用不同信任域用户。

## 服务端要求与验证

需要支持 v2 和一次性 enrollment 的 Gaia channel-server/Admin。新 PG 使用 Gaia 基线；既有 PG 由运维手工应用 `channel_migration_tool_executor_v2.sql` 后再应用 `channel_migration_tool_executor_enrollment.sql`，SQLite dev 库按最终嵌入基线重建。进程启动只读探测，不执行 DDL；未结清 v1 任务先人工结清/明确终止。旧明文配置下载入口已移除。

```bash
.venv/bin/python -m unittest discover -s tests -v
```

独立测试覆盖四种工作流、文件引用、队列/续租/恢复、配对私密落盘和 v2 fixture。Gaia 服务端另有真实 Go/Python 联调，验证只传一次性码 → 自动配置 → WS → 文件输入/产物上传 → 持久结果确认。真实 Muse wake、视觉与模型仍需部署环境验收。仓库本身不要求安装 Gaia Go 源码或数据库。
