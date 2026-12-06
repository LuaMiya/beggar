# 要饭插件 (beggar)

给晴月的 DeepSeek 账号发一张充值二维码。配置里填好账号密码和固定金额档位，
有人愿意给钱（买糖、投喂、续饭钱），她就把码递过来。

## 工具

| 工具 | 作用 |
|---|---|
| `ds_login` | 登录并保存 token。不带参数先用配置里的邮箱密码试；账密走不通且配了手机号，会开浏览器把短信发出去，然后等你带 `code` 再调一次 |
| `ds_topup_qr` | 按固定档位下单、本地画二维码，**插件自己把图发到当前会话**，返回订单号和支付链接；出码后自动盯单 |

模型只需要在工具返回后补一句带语气的话，不用自己贴图片标签。

## 行为约定

- **出码**：有 5 分钟内没付的同金额单就复用，不重复开新单
- **回报**：付款成功/失败由后台轮询发现，通过 `publish_notice` 把事实交给模型，由模型结合语境转述，插件不直接发死板通知
- **超时**：默认静默（只记日志），`silent_expire` 关掉才会提一句
- **旁路**：往 `<插件数据目录>/outbox/*.json` 丢一个带令牌的订单描述，插件会自己发图并盯单（给外部脚本用）。
  需要 `{"token": "<outbox_token>", "sid": "qq:dm:123456", "amount": "10", "order_id": "..."}`；
  `token` 在 `token.json` 的 `outbox_token` 字段里，只投给 bot 最近说过话的会话（群里需 @ 过才作数）。

## 配置

`email` / `password` / `mobile` / `area_code`、`amounts`（固定档位）、`default_method` / `fallback_method`、
`auto_report`、`silent_expire`、`notify_session`、`poll_interval`、`poll_timeout`、`sms_port`、`qr_scale`、`save_orders`

## 海报

出码后会自动套一张海报：金额、平台、有效期、订单尾号、感谢语都在上面。
海报用 Pillow + Noto CJK 画，画不出来就老老实实发裸码，不影响收款。

可调：`poster`（开关）、`poster_title`、`poster_platform`、`poster_thanks`（感谢语，可多行）、
`poster_ttl_minutes`（画面上写的有效期，默认 120 分钟）、`poster_tz_offset`（默认 +8）。

## 依赖

`dsup.py` 是零依赖客户端，内置 QR 编码器与 PNG 写出器；
海报那层要 `pip install pillow`（可选，装不上就退化发裸码）。
短信那条路要本机有 chromium（root 下必须 `--no-sandbox`，已自动加）。

## 踩过的坑

- 工具方法第一个参数必须留给 `event`：框架调用是 `func(event, **args)`，签名写成 `(self, amount="")` 会报
  `got multiple values for argument 'amount'`
- 手机号注册的账号：`/auth-api/v0/users/login` 填手机号会 `PASSWORD_OR_USER_NAME_IS_WRONG`，
  `mobile`+密码会 `RISK_DEVICE_DETECTED`；`login_by_mobile_sms` 直接调会 `LOGIN_TO_EXISTING_ACCOUNT`。
  可行路线是浏览器里走页面登录，token 在 `localStorage.userToken`（JSON，取 `value`）
- 二维码有时效，出码即发，别攒
