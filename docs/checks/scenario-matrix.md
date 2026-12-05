# 场景 × 结果矩阵（端到端）

- 生成时间（UTC）：2026-12-05T01:31:59Z
- 运行模式：local-uvicorn
- 场景总数：16；通过：16；必测场景：16；必测通过：16

| 场景 | 名称 | 对应 AC | 关键断言 | 结果 | 耗时(s) |
| --- | --- | --- | --- | --- | --- |
| S01 | 正常调用 | AC2 | HTTP 200；provider=primary；attempts=1；usage 完整；mock 仅收到 1 次请求 | PASS | 0.928 |
| S02 | 重试后成功 | AC2 | 上游前两次 500、第三次成功；客户端 200；attempts=3；mock 收到 3 次 | PASS | 1.095 |
| S03 | 熔断后走备用 | AC2 | 主厂商连续失败触发熔断；成功切换到 backup；下一次请求跳过主厂商 | PASS | 1.829 |
| S04 | 全部厂商失败返回 502 | AC2 | 两家厂商均 503；网关 502；error.code=all_providers_failed；两家各尝试 3 次 | PASS | 1.529 |
| S05 | Schema 不合格修复成功 | AC2 | 上游返回带围栏/尾逗号/字符串数字；网关修复为合法 JSON；risk_level 为整数 | PASS | 0.765 |
| S06 | 配额超限返回 429 | AC2 | 组织配额 2 次/分钟；第 3 次 429；带 Retry-After；未触达上游 | PASS | 2.054 |
| S07 | 脱敏往返 | AC3 | 上游收到的请求体不含手机号/邮箱原值（断言）；客户端响应已还原原值 | PASS | 0.826 |
| S08 | 流式首字超时 | AC2 | 两家厂商均延迟 3s 才出首字；网关 504；error.code=first_token_timeout | PASS | 3.946 |
| S09 | 客户端断开 | AC2 | 客户端读到 2 个数据块后断开；审计状态置 client_disconnected；网关仍健康 | PASS | 1.089 |
| S10 | 全局开关停用 | AC2 | 开关开启后请求 503 gateway_disabled；上游零调用；关闭后恢复 200 | PASS | 1.205 |
| S11 | 内容安全拦截 | AC2 | 上游 400 content_policy_violation；网关 403 content_blocked；不重试、不切备用 | PASS | 0.711 |
| S12 | usage 缺失自动估算 | AC2 | 上游响应无 usage；网关补齐估算值；响应头与审计标记 estimated | PASS | 0.741 |
| S13 | 429 + Retry-After 重试成功 | AC2 | 上游首次 429 带 Retry-After: 1；网关等待后重试成功；attempts=2 | PASS | 1.7 |
| S14 | 非法 JSON 响应 | AC2 | 两家厂商均返回非法 JSON；网关重试后 502；provider_errors 标记 invalid_json | PASS | 1.634 |
| S15 | 流式中途断开 | AC2 | 上游发送 2 个数据块后断流；客户端收到 stream_interrupted 错误事件；审计可查 | PASS | 0.911 |
| S16 | 流式正常返回 | AC2 | SSE 连续输出并以 [DONE] 收尾；审计状态 ok；provider=primary | PASS | 0.912 |
