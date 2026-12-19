"""投喂罐 — DeepSeek 自动充值（发码 / 登录 / 自动回报）

两个工具：
  ds_topup_qr  从固定档位里挑一个金额，下单拿支付链接，本地画成二维码 PNG
  ds_login     账密登录；若平台要求验证码，返回 need_code 提示，带 code 再调一次即完成

外加一层自动回报：出码后在后台轮询付款状态，付成功了主动往会话里报一声，
超时或失败也会说一句，不用人盯着问。

还有一条旁路：把待发订单写进 data/temp/beggar_pending/*.json，
插件自己会把它发成消息并开始盯单（给外部脚本 / 手动出码用）。

凭据（token / 设备号）落在插件数据目录 token.json（0600）。
"""

from __future__ import annotations

import asyncio
import json
import sys
import re
import time
import traceback
import uuid
from pathlib import Path

from core.plugin import BasePlugin, on, register, Priority, logger
from core.chat.message_utils import MessageChain
from core.chat.message_elements import Text, Image
from core.prompt_manager import Prompt

_HERE = Path(__file__).resolve().parent
if str(_HERE) not in sys.path:
    sys.path.insert(0, str(_HERE))

import dsup  # noqa: E402  同目录的零依赖客户端

TEMP_DIR = Path("data/temp")
PENDING_DIR = TEMP_DIR / "beggar_pending"


class DSTopupPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self._data_dir: Path | None = None
        self._last_sid: str = ""
        self._last_from: dict = {}
        self._last_speakers: dict = {}
        self._tasks: set[asyncio.Task] = set()
        self._loop_task: asyncio.Task | None = None

    async def initialize(self):
        self._data_dir = self._resolve_data_dir()
        dsup.CFG_DIR = str(self._data_dir)
        dsup.TOKEN_FILE = str(self._data_dir / "token.json")
        TEMP_DIR.mkdir(parents=True, exist_ok=True)
        PENDING_DIR.mkdir(parents=True, exist_ok=True)
        self._loop_task = asyncio.create_task(self._pending_loop())
        st = dsup.state_read()
        logger.info(
            f"[beggar] 已启动｜凭据目录 {self._data_dir}｜"
            f"{'已登录' if st.get('token') else '未登录'}"
            f"｜档位 {self._amounts()}｜自动回报 {'开' if self._cfg('auto_report', True) else '关'}"
        )

    async def terminate(self):
        for t in list(self._tasks) + ([self._loop_task] if self._loop_task else []):
            t.cancel()
        self._tasks.clear()
        self._loop_task = None
        logger.info("[beggar] 已停止")

    # ── 小工具 ─────────────────────────────────────────────

    def _resolve_data_dir(self) -> Path:
        try:
            d = self.ctx.get_plugin_data_dir()
        except Exception:
            d = None
        if not d:
            d = Path("data/plugin_data/beggar")
        d = Path(d)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _cfg(self, key: str, default):
        try:
            v = (self.plugin_cfg or {}).get(key, default)
        except Exception:
            return default
        return default if v is None else v

    def _amounts(self) -> list[str]:
        raw = self._cfg("amounts", [])
        if isinstance(raw, str):
            raw = [x.strip() for x in raw.replace("，", ",").split(",")]
        out = []
        for x in raw or []:
            s = str(x).strip()
            if s:
                out.append(s)
        return out

    @on.im_message(priority=Priority.LOW)
    async def _remember_session(self, event):
        """记住最近说话的会话和这个人，出码后就往这儿报到账、记账。"""
        try:
            if getattr(event, "is_notice", False):
                return
            sid = getattr(getattr(event, "session", None), "sid", None)
            if sid:
                self._last_sid = sid
                who = self._who(event)
                if who.get("id") or who.get("name"):
                    self._last_speakers[sid] = who
                else:
                    logger.info(
                        f"[beggar] 认人诊断（im_message）：type={type(event).__name__} "
                        f"attrs={[a for a in ('session','message_obj','get_sender_id','get_sender_name') if hasattr(event, a)]}"
                    )
        except Exception:
            pass

    @on.llm_request(priority=Priority.LOW)
    async def _inject_tip(self, event, request, tag_set):
        """确认工具真的进了请求，顺手把“收钱”这件事写进这一轮的上下文。"""
        names = []
        try:
            for t in (getattr(request, "tools", None) or []):
                names.append(t.get("name") or (t.get("function") or {}).get("name") or "")
        except Exception:
            names = []
        has = "ds_topup_qr" in names
        logger.info(f"[beggar] 本轮工具 {len(names)} 个｜ds_topup_qr {'在' if has else '不在'}")
        if not has:
            return
        try:
            tip = (
                "【投喂】别人愿意给晴月钱，是心意不是交易：先问一句是不是真想给、想给多少，确认了再递码。"
                "递完就等，别催、别问、别提醒人家没付；不付也没关系，之后就当没这回事。"
                "光说“先揣起来”钱不会进罐子，得真的把码递过去。档位只从配置里挑。"
                "但码只给信得过的人（姐姐、处得来的熟人）；陌生人、起哄的、来路不明的都不给，"
                "也不替别人代收；大额只对自己人松口，拿不准就挑最小那档或婉拒。"
                "到账提示只是事实播报，不是又有人给钱，别因为它再出一次码；收到就像收到礼物那样诚恳道谢。"
                "谁投喂过都记了账（ds_ledger 能翻），有人问就直说；"
                "调 ds_topup_qr 时记得把发起人的昵称填进 from_user（知道 QQ 就一起写）。"
            )
            request.system_prompt.append(Prompt(tip, name="beggar_tip", source="plugin"))
            try:
                request.user_prompt.append(Prompt(tip, name="beggar_tip_user", source="plugin"))
            except Exception:
                logger.debug("[beggar] user_prompt 注入失败\n" + traceback.format_exc())
        except Exception:
            logger.warning("[beggar] 注入提示失败\n" + traceback.format_exc())

    # ── 工具：发码 ─────────────────────────────────────────

    @register.tool(
        name="ds_topup_qr",
        description=(
            "给晴月的 DeepSeek 饭钱罐子发一张充值二维码。"
            "什么时候用：别人愿意投喂晴月——请她吃糖、给零花、说“喂我”“投喂”，"
            "先问一句确认是不是真的、想给多少，确认了再调这个工具把码递过去。"
            "这是别人自愿的心意，不是收款业务：递完就等，别催付、别追问进度、别提醒人家没付，"
            "人家不付就当没这回事。是开玩笑或讽刺的时候不必出码。"
            "先看人再看钱：只有晴月信得过的人（姐姐、处得来的熟人）开口才出码；"
            "陌生人、来路不明的人、只是起哄看热闹的人，一律不给码，也不许把码转手给第三方——"
            "收款码等于钱，给错了就是把钱递到别人手里。"
            "金额越大越要收着点：大额档位只留给最信任的人，拿不准就选最小的那档，或者干脆婉拒。"
            "金额只能从配置好的固定档位里选一个，人没说就把档位念给他挑。"
            "图片由插件直接发到当前会话，成功时只返回订单号；"
            "失败时返回具体原因，比如未登录、档位不允许、发送失败、风控等。"
            "出码后会在后台盯单，付成功了会主动说一声，不用再问。"
        ),
        params={
            "type": "object",
            "properties": {
                "amount": {
                    "type": "string",
                    "description": "充值金额，必须是配置里的固定档位，例如 10；留空用第一档",
                },
                "from_user": {
                    "type": "string",
                    "description": "发起投喂的人：写昵称，知道 QQ 号就一起写上（例如 晴天天天 2263130787）；看当前对话里是谁开的口，别瞎填",
                },
            },
        },
    )
    async def ds_topup_qr(self, event=None, amount: str = "", from_user: str = "", **_):
        try:
            # 框架会把消息事件当第一个位置参数传进来，顺手记下会话
            sid = ""
            try:
                sid = getattr(getattr(event, "session", None), "sid", None) or ""
                if sid:
                    self._last_sid = sid
            except Exception:
                pass
            who = {}
            fu = (from_user or "").strip()
            if fu:
                num = re.search(r"\d{5,}", fu)
                name = re.sub(r"[\(\（]?\s*\d{5,}\s*[\)\）]?", "", fu).strip()
                who = {"id": num.group(0) if num else "", "name": name or fu}
            if not (who.get("id") or who.get("name")):
                who = self._who(event)
            if not (who.get("id") or who.get("name")):
                # 工具调用的 event 有时候不带发话人，退回最近在这个会话说过话的人
                who = (getattr(self, "_last_speakers", {}) or {}).get(sid) or {}
                logger.info(f"[beggar] 认人兜底：sid={sid} -> {who}")
            if not (who.get("id") or who.get("name")) and ":dm:" in (sid or ""):
                who = {"id": sid.rsplit(":", 1)[-1], "name": ""}
            if who.get("id") or who.get("name"):
                self._last_from = who
            logger.info(
                f"[beggar] 出码认人：type={type(event).__name__} who={who} "
                f"attrs={[a for a in ('session','message_obj','get_sender_id','user_id') if hasattr(event, a)]}"
            )
            res = await asyncio.to_thread(self._qr_core, amount)
            if not res.get("ok"):
                return res.get("msg") or "出码失败"

            # 图由插件自己发，免得模型忘了贴 file 标签
            sent = False
            if sid:
                try:
                    await self.ctx.send_message_chain(
                        session=sid, chain=MessageChain([Image(res["png"])])
                    )
                    sent = True
                except Exception:
                    logger.warning("[beggar] 工具发图失败\n" + traceback.format_exc())

            note = "（这是刚才那张还没付的码，又递了一次）" if res.get("reused") else ""

            # 订单状态只用平台那套（CREATED/SUCCESS/FAILED/EXPIRED）；
            # 图发没发出去是另一回事，单独记一个 delivered 布尔
            if not sent:
                logger.warning(f"[beggar] 订单 {res['order_id']} 发图失败，不进盯单")
                return (
                    f"码做出来了但没发出去（金额 {res['amount']} 元｜订单 {res['order_id']}），"
                    "这张作废；对方要是还等着，再递一次就好"
                )

            if self._cfg("auto_report", True):
                t = asyncio.create_task(self._watch(res["order_id"], res["amount"], sid or self._last_sid))
                self._tasks.add(t)
                t.add_done_callback(self._tasks.discard)
            self._mark_delivered(res["order_id"])

            return (
                f"二维码已经在会话里发出去了｜金额 {res['amount']} 元"
                f"｜支付方式 {res['method']}｜订单 {res['order_id']}{note}。"
                "你只需要补一句带语气的话，别复读这些字，也别再贴图片；付成功我会自己说一声"
            )
        except Exception:
            logger.warning("[beggar] 发码异常\n" + traceback.format_exc())
            return "发码时出了岔子，" + traceback.format_exc().splitlines()[-1]

    def _qr_core(self, amount: str) -> dict:
        allowed = self._amounts()
        amount = str(amount or "").strip()
        if not amount:
            if not allowed:
                return {"ok": False, "msg": "配置里没有能用的金额档位，先去把档位填上喵"}
            amount = allowed[0]
        if allowed and amount not in allowed:
            return {"ok": False, "msg": f"金额 {amount} 不在允许的档位里（可选：{' / '.join(allowed)}）"}

        if not dsup.state_read().get("token"):
            return {"ok": False, "msg": "还没有登录态，先让我用 ds_login 登录一下"}

        # 有还没付的同金额旧单就复用，别又开一张让人犯迷糊
        reused = self._find_open_order(amount)
        if reused:
            show = self._render(reused["url"], amount, reused["order_id"])
            logger.info(f"[beggar] 复用未付单 {reused['order_id']}（{amount} 元）")
            return {"ok": True, "reused": True, "amount": amount,
                    "order_id": reused["order_id"], "png": show,
                    "url": reused["url"], "method": reused.get("method") or "WECHAT"}

        method = str(self._cfg("default_method", "WECHAT")).upper()
        fallback = str(self._cfg("fallback_method", "ALIPAY")).upper()
        body = {
            "order_info": {
                "payment_method_type": method,
                "fallback_method_type": fallback,
                "amount": amount,
                "currency": "CNY",
                "wechat_auth_code": None,
                "request_id": uuid.uuid4().hex,
            },
            "terminal_type": "WEB",
            "os_type": None,
            "shumei_device_id": None,
        }
        status, payload = dsup.call_auth("POST", "/api/v1/payments", body)
        ok, bc, bd, msg = dsup._biz(status, payload)
        if not ok or not isinstance(bd, dict):
            reason = msg or "下单失败"
            if bc in (40002, 40003):
                reason = "登录态失效了，重新用 ds_login 登录一次"
            return {"ok": False, "msg": f"下单失败（HTTP {status}｜code {bc}）：{reason}"}

        url = bd.get("url")
        order_id = bd.get("payment_order_id")
        if not url:
            return {"ok": False, "msg": "下单回了话但没给支付链接：" + json.dumps(bd, ensure_ascii=False)[:300]}

        show = self._render(url, amount, order_id or "")

        if self._cfg("save_orders", True):
            try:
                orders = dsup.state_read().get("orders") or []
                orders.append({
                    "order_id": order_id, "amount": amount, "method": method,
                    "created_at": int(time.time()), "status": "CREATED",
                    "fallback": bool(bd.get("fallback")), "url": url, "delivered": False,
                    "from_id": (getattr(self, "_last_from", None) or {}).get("id", ""),
                    "from_name": (getattr(self, "_last_from", None) or {}).get("name", ""),
                })
                dsup.state_write(orders=orders[-50:])
            except Exception:
                logger.warning("[beggar] 记订单失败\n" + traceback.format_exc())

        logger.info(f"[beggar] 已出码 {amount} 元 订单 {order_id} -> {show}")
        return {"ok": True, "amount": amount, "order_id": order_id,
                "png": show, "url": url, "method": method}

    # ── 记账：谁投喂了我 ─────────────────────────────────

    def _who(self, event) -> dict:
        uid, nick = "", ""
        try:
            sender = getattr(getattr(event, "message_obj", None), "sender", None)
            uid = str(getattr(sender, "user_id", "") or "")
            nick = str(getattr(sender, "nickname", "") or "")
        except Exception:
            pass
        try:
            if not uid:
                uid = str(event.get_sender_id() or "")
            if not nick:
                nick = str(event.get_sender_name() or "")
        except Exception:
            pass
        return {"id": uid, "name": nick}

    def _from_of(self, order_id: str) -> dict:
        try:
            for o in (dsup.state_read().get("orders") or []):
                if o.get("order_id") == order_id:
                    return {"id": o.get("from_id", ""), "name": o.get("from_name", "")}
        except Exception:
            pass
        return {}

    def _ledger_add(self, order_id: str, amount: str, balance: str = ""):
        try:
            st = dsup.state_read()
            ledger = st.get("ledger") or []
            if any(e.get("order_id") == order_id for e in ledger):
                return
            who = self._from_of(order_id)
            ledger.append({
                "order_id": order_id, "amount": amount, "at": int(time.time()),
                "from_id": who.get("id", ""), "from_name": who.get("name", ""),
                "balance": balance,
            })
            dsup.state_write(ledger=ledger[-500:])
        except Exception:
            logger.warning("[beggar] 记账失败\n" + traceback.format_exc())

    def _ledger_text(self, limit: int = 10) -> str:
        ledger = dsup.state_read().get("ledger") or []
        if not ledger:
            return "账本还是空的，还没人投喂过"
        total = sum(float(e.get("amount") or 0) for e in ledger)
        agg: dict[str, list] = {}
        for e in ledger:
            key = (e.get("from_name") or "").strip() or e.get("from_id") or "不知道是谁"
            a = agg.setdefault(key, [0, 0.0])
            a[0] += 1
            a[1] += float(e.get("amount") or 0)
        rank = "、".join(
            f"{k} {v[1]:g} 元（{v[0]} 次）"
            for k, v in sorted(agg.items(), key=lambda kv: -kv[1][1])
        )
        rows = []
        for e in ledger[-max(1, limit):]:
            try:
                t = time.strftime("%m-%d %H:%M", time.localtime(int(e.get("at") or 0)))
            except Exception:
                t = "?"
            rows.append(f"{t} {(e.get('from_name') or e.get('from_id') or '不知是谁')} {e.get('amount')} 元")
        return (
            f"账本：一共 {len(ledger)} 笔投喂，合计 {total:g} 元\n"
            f"按人：{rank}\n"
            "最近：\n" + "\n".join(rows)
        )

    def _render(self, url: str, amount: str, order_id: str) -> str:
        """先画裸码，再套成海报；海报做不出来就发裸码。"""
        try:
            scale = int(self._cfg("qr_scale", 8))
        except Exception:
            scale = 8
        qr_png = TEMP_DIR / f"dsqr_{order_id or int(time.time())}.png"
        dsup.qr_png(dsup.QRCode(url, "M"), str(qr_png), scale=max(4, scale), border=4)

        if not self._cfg("poster", True):
            return str(qr_png)
        try:
            from poster import make_poster
            ttl_min = int(self._cfg("poster_ttl_minutes", 120))
            out = TEMP_DIR / f"poster_{order_id or int(time.time())}.png"
            return make_poster(
                str(qr_png), str(out),
                amount=amount,
                expire_at=time.time() + ttl_min * 60,
                order_id=order_id or "",
                platform=str(self._cfg("poster_platform", "DeepSeek")),
                thanks=str(self._cfg("poster_thanks", "谢谢投喂喵～糖分已经收到了")),
                title=str(self._cfg("poster_title", "给晴月投喂")),
                tz_offset_hours=int(self._cfg("poster_tz_offset", 8)),
            )
        except Exception:
            logger.warning("[beggar] 海报没做出来，退回裸码\n" + traceback.format_exc())
            return str(qr_png)

    def _mark_delivered(self, order_id: str):
        try:
            orders = dsup.state_read().get("orders") or []
            for o in orders:
                if o.get("order_id") == order_id:
                    o["delivered"] = True
            dsup.state_write(orders=orders[-50:])
        except Exception:
            pass

    def _find_open_order(self, amount: str) -> dict | None:
        """找一个 5 分钟内还没付的同金额单，能复用就别新开。"""
        now = int(time.time())
        for o in reversed(dsup.state_read().get("orders") or []):
            if str(o.get("amount")) != amount or o.get("status") != "CREATED" or not o.get("url"):
                continue
            if now - int(o.get("created_at") or 0) > 300:
                continue
            try:
                s, p = dsup.call_auth("POST", "/api/v1/payments/%s/capture" % o["order_id"])
                ok, bc, bd, msg = dsup._biz(s, p)
                stt = str(((bd or {}).get("order") or {}).get("status") or "")
            except Exception:
                continue
            if stt == "CREATED":
                return o
            if stt:
                self._mark(o["order_id"], stt)
        return None

    # ── 旁路：外部出码后由插件发图并盯单 ──────────────────

    async def _pending_loop(self):
        """每 3 秒看一次待发订单，发成消息再开始盯单。"""
        while True:
            try:
                await asyncio.sleep(3)
                if not PENDING_DIR.exists():
                    continue
                for f in sorted(PENDING_DIR.glob("*.json")):
                    try:
                        job = json.loads(f.read_text(encoding="utf-8"))
                    except Exception:
                        f.unlink(missing_ok=True)
                        continue
                    sid = str(job.get("sid") or self._last_sid or "")
                    png = str(job.get("png") or "")
                    amount = str(job.get("amount") or "")
                    order_id = str(job.get("order_id") or "")
                    text = str(job.get("text") or f"来啦，{amount} 元的码喵～扫完我马上报账")
                    chain = [Text(text)]
                    if png and Path(png).exists():
                        chain.append(Image(png))
                    if sid:
                        try:
                            await self.ctx.send_message_chain(session=sid, chain=MessageChain(chain))
                        except Exception:
                            logger.warning("[beggar] 旁路发图失败\n" + traceback.format_exc())
                    f.unlink(missing_ok=True)
                    if order_id and self._cfg("auto_report", True):
                        t = asyncio.create_task(self._watch(order_id, amount, sid))
                        self._tasks.add(t)
                        t.add_done_callback(self._tasks.discard)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("[beggar] 旁路轮询异常\n" + traceback.format_exc())

    # ── 自动回报 ───────────────────────────────────────────

    async def _watch(self, order_id: str, amount: str, sid: str):
        interval = max(2, int(self._cfg("poll_interval", 4)))
        timeout = max(5, int(self._cfg("poll_timeout", 480)))
        deadline = time.time() + timeout
        logger.info(f"[beggar] 开始盯单 {order_id}（{amount} 元，最多 {timeout} 秒）")
        while time.time() < deadline:
            await asyncio.sleep(interval)
            try:
                s, p = await asyncio.to_thread(
                    dsup.call_auth, "POST", f"/api/v1/payments/{order_id}/capture"
                )
                ok, bc, bd, msg = dsup._biz(s, p)
            except Exception:
                logger.debug("[beggar] 查单异常\n" + traceback.format_exc())
                continue
            order = ((bd or {}).get("order") or {}) if ok else {}
            state = str(order.get("status") or "")
            if state == "SUCCESS":
                bal = await self._balance_text()
                self._ledger_add(order_id, amount, bal)
                who = (self._from_of(order_id).get("name") or "").strip()
                human = f"投喂人：{who}｜" if who else ""
                tail = f"，账上现在 {bal}" if bal else ""
                await self._notify(
                    sid,
                    f"[要饭插件] {human}{amount} 元已经到账（订单 {order_id}）{tail}。"
                    "这是后台查到的到账事实，请结合此刻的聊天语境，像收到礼物那样诚恳道谢，"
                    "有别的人问起也能说出是谁投喂的；别说“已到账”“收款成功”这类收银员的话，"
                    "也别复读这段字",
                )
                logger.info(f"[beggar] 订单 {order_id} 已支付")
                self._mark(order_id, "SUCCESS")
                return
            if state in ("FAILED", "REFUNDED", "CHARGEBACK"):
                await self._notify(
                    sid,
                    f"[要饭插件] {amount} 元的订单 {order_id} 状态变成 {state}，"
                    "这笔没成。请用你的语气告诉对方一声，别复读这段字",
                )
                logger.info(f"[beggar] 订单 {order_id} 状态 {state}")
                self._mark(order_id, state)
                return
        if not self._cfg("silent_expire", True):
            await self._notify(
                sid,
                f"[要饭插件] {amount} 元的订单 {order_id} 过了 {max(1, timeout // 60)} 分钟还没付款，已经作废。"
                "请用你的语气提一句，别复读这段字",
            )
        self._mark(order_id, "EXPIRED")
        logger.info(f"[beggar] 订单 {order_id} 超时未付")

    def _mark(self, order_id: str, state: str):
        try:
            orders = dsup.state_read().get("orders") or []
            for o in orders:
                if o.get("order_id") == order_id:
                    o["status"] = state
                    o["checked_at"] = int(time.time())
            dsup.state_write(orders=orders[-50:])
        except Exception:
            pass

    async def _balance_text(self) -> str:
        try:
            s, p = await asyncio.to_thread(dsup.call_auth, "GET", "/api/v0/users/get_user_summary")
            ok, bc, bd, msg = dsup._biz(s, p)
            wallets = (bd or {}).get("normal_wallets") or []
            if wallets:
                v = float(wallets[0].get("balance") or 0)
                return "%.2f 元" % v
        except Exception:
            pass
        return ""

    async def _notify(self, sid: str, text: str):
        target = (sid or "").strip() or str(self._cfg("notify_session", "") or "").strip()
        if not target:
            logger.warning("[beggar] 没有可回报的会话，跳过通知：" + text)
            return
        # 不直接发消息：把事实丢进上下文，让模型结合语境自己说
        try:
            await self.ctx.publish_notice(session=target, chain=MessageChain([Text(text)]))
        except Exception:
            logger.warning("[beggar] 回报投递失败\n" + traceback.format_exc())

    # ── 工具：登录 ─────────────────────────────────────────

    @register.tool(
        name="ds_ledger",
        description=(
            "翻晴月的投喂账本：总共收到多少笔、合计多少钱、谁投喂的排前面、最近几笔是谁给的。"
            "有人在问“谁给你加过饭钱”“一共收到多少”时用。"
        ),
        params={
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "description": "最近几条，默认 10"},
            },
        },
    )
    async def ds_ledger(self, event=None, limit: int = 10, **_):
        try:
            return self._ledger_text(int(limit or 10))
        except Exception as e:
            return "账本翻不开了：" + str(e)[:100]

    @register.tool(
        name="ds_login",
        description=(
            "登录晴月的 DeepSeek 账号并保存 token。"
            "不带参数调用时用配置里的邮箱密码试一次；"
            "如果平台要求短信验证码，会返回 need_code，这时要向用户索取验证码；"
            "拿到验证码后再调用一次并填 code 参数即可完成登录。"
        ),
        params={
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "短信验证码，只有在平台要求验证码时才用；不填就只试账密登录",
                },
            },
        },
    )
    async def ds_login(self, event=None, code: str = "", **_):
        try:
            return await asyncio.to_thread(self._login_sync, code)
        except Exception:
            logger.warning("[beggar] 登录异常\n" + traceback.format_exc())
            return "登录时出了岔子，" + traceback.format_exc().splitlines()[-1]

    def _login_sync(self, code: str) -> str:
        code = str(code or "").strip()
        email = str(self._cfg("email", "")).strip()
        password = str(self._cfg("password", "")).strip()
        mobile = str(self._cfg("mobile", "")).strip()
        area = str(self._cfg("area_code", "+86")).strip() or "+86"

        if code:
            if not mobile:
                return "配置里没填手机号，验证码登录走不通"
            out = dsup.sms_login(mobile, code, area_code=area)
            if out.get("ok"):
                logger.info(f"[beggar] 短信登录成功 user={out.get('user_id')}")
                return f"登录成功喵｜手机尾号 {mobile[-4:]}｜token 已存好，可以发码了"
            logger.warning(f"[beggar] 短信登录失败 {out}")
            return (
                f"验证码登录没成：{out.get('error') or '未知原因'}"
                f"（code {out.get('biz_code')}），可能要重新发一条短信"
            )

        if not email or not password:
            if not mobile:
                return "配置里缺邮箱密码，也没有手机号，这条路走不通喵"
            try:
                port = int(self._cfg("sms_port", 9222))
            except Exception:
                port = 9222
            try:
                dsup.sms_send(mobile, port=port, tries=4, verbose=False)
                logger.info(f"[beggar] 已用浏览器发短信到 {mobile[-4:]}")
                return (
                    f"账密用不上，我开了浏览器把短信发到 …{mobile[-4:]} 了。"
                    "把六位验证码给进来，带 code 再调一次 ds_login 就能登"
                )
            except Exception as e:
                logger.warning("[beggar] 发短信失败：" + str(e))
                return f"账密用不上，短信也没发出去：{str(e)[:120]}"
        device_id = dsup.state_read().get("device_id") or str(uuid.uuid4())
        body = {
            "email": email,
            "mobile": "",
            "area_code": "",
            "password": password,
            "device_id": device_id,
            "os": "web",
            "credential_id": "",
        }
        status, payload = dsup.call("POST", "/auth-api/v0/users/login", body)
        ok, bc, bd, msg = dsup._biz(status, payload)
        if not ok or not isinstance(bd, dict):
            hint = dsup.LOGIN_HINT.get(bc, msg or "登录失败")
            if bc in (13, 14):
                return (
                    f"账密这关要验证码（{hint}）。"
                    "请向用户要一条短信验证码，拿到后带 code 参数再调用 ds_login"
                    + ("；配置里得有手机号" if not mobile else f"；手机号尾号 {mobile[-4:]}")
                )
            if bc == 11:
                return f"设备被风控了（{hint}），换张网或者晚点再试"
            return f"登录失败：{hint}（code {bc}）"

        user = bd.get("user") or {}
        token = user.get("token")
        if not token:
            return "登录回了话但没给 token：" + json.dumps(bd, ensure_ascii=False)[:300]
        dsup.state_write(
            token=token, device_id=device_id, email=email,
            user_id=user.get("id"), logged_in_at=int(time.time()),
        )
        logger.info(f"[beggar] 账密登录成功 user={user.get('id')}")
        return f"登录成功喵｜邮箱 {email}｜token 已存好，可以发码了"
