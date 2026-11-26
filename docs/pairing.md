# 一次性配对协议

Admin 为指定租户/节点签发 80 位随机码（16 位 Base32，显示时分四组），固定 10 分钟有效，只存 SHA-256 哈希及签发时节点 revision。新码取代旧码；节点权限/目录等 revision 变化使待兑换码失效。此为 enrollment，借鉴设备配对原则，不是标准 OAuth Device Flow。

用户只在可信 Muse 主对话提供地址、tenant_id、executor_id 和短时码。`pair` 从 stdin 读取码，通过可信 HTTPS 根地址的 `POST /api/tool-executors/enroll` 提交这三个字段。不在 URL/参数中传码，不用 curl 展示响应。服务端拒绝 Origin/query、超过 4KiB 请求、重复键和未知字段。每实例 token bucket 5/s、突发 20；跨实例的一次消费由数据库事务保证。

服务端核对租户有效、指定节点、码哈希/到期/绑定 revision，锁住节点后在同一事务生成长期 token、只存其哈希、递增凭据 revision/epoch、清空一次性码并写无秘密审计。生成码不打断已有连接，成功兑换才轮换旧密钥。

成功响应仅由 Python 客户端消费：身份与到期校验、TLS 验证、不跟随重定向、限制响应大小，直接原子写 600 权限 .env。不向 stdout、模型上下文或 Git 输出 token。代理也应禁用配对端点的请求/响应 body 日志。

响应丢失或本机落盘失败可能发生在消费提交之后，不能重放取回密钥。修复故障后由 Admin 签发新码，不自动重试。已有 .env 默认拒绝覆盖；--replace 仅用于明确的同节点轮换，要求 Connector 已停，保留本地工具/状态路径。

配对码仍是短时凭证，持有人可能抢先兑换；仅交给可信 Muse 并核对 server 地址。它不代替目录审批或逐 agent/tool 授权。真实 Muse 的持久进程、hook/wake、模型和视觉能力仍需部署验收，doctor READY 仅表示连接/目录阶段。
