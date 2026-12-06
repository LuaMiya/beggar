"""投喂罐 — DeepSeek 自动充值（发码 / 登录 / 自动回报）

两个工具：
  ds_topup_qr  从固定档位里挑一个金额，下单拿支付链接，本地画成二维码 PNG
  ds_login     账密登录；若平台要求验证码，返回 need_code 提示，带 code 再调一次即完成

外加一层自动回报：出码后在后台轮询付款状态，付成功了主动往会话里报一声，
超时或失败也会说一句，不用人盯着问。

还有一条旁路：往插件数据目录下的 outbox/ 写一个带令牌的 JSON，
插件自己会把它发成消息并开始盯单（给外部脚本 / 手动出码用）。
令牌见 token.json 的 outbox_token 字段，只投给你最近说过话的会话。

凭据（token / 设备号）落在插件数据目录 token.json（0600）。
"""

from __future__ import annotations

import asyncio
import hmac
import json
import os
import sys
import threading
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

# 先按框架默认布局猜一个位置；initialize 里会用 ctx.get_plugin_data_dir() 纠偏，
# 免得被 --data-dir 指到别处时把图写进 cwd
TEMP_DIR = Path("data/temp")
OUTBOX_DIR = Path("data/plugin_data/beggar/outbox")
# token.json 是读-改-写，下单线程（to_thread）和事件循环会同时动它，得有一把锁
# 锁本身在 dsup 里（state_read/state_write 都用它），这里只是借来把多步读改写串起来
_STATE_LOCK = dsup._STATE_LOCK


def _pick_temp_dir(plugin_data_dir: Path) -> Path:
    """优先用框架的临时目录（会被 AsyncTempMonitor 定期清理，正合适放二维码这种一次性文件）。"""
    try:
        from core.utils.path_utils import get_data_path
        return Path(get_data_path()) / "temp"
    except Exception:
        return plugin_data_dir.parent / "temp"


class DSTopupPlugin(BasePlugin):
    def __init__(self, ctx, cfg: dict):
        super().__init__(ctx, cfg)
        self._data_dir: Path | None = None
        self._last_sid: str = ""
        self._known_sids: set[str] = set()
        self._ob_token: str = ""
        self._tasks: set[asyncio.Task] = set()
        self._loop_task: asyncio.Task | None = None

    async def initialize(self):
        global TEMP_DIR, OUTBOX_DIR
        self._data_dir = self._resolve_data_dir()
        dsup.CFG_DIR = str(self._data_dir)
        dsup.TOKEN_FILE = str(self._data_dir / "token.json")
        TEMP_DIR = _pick_temp_dir(self._data_dir)
        # 旁路投递目录放在插件自己的数据目录下，权限 0700，只给本机同用户脚本用
        OUTBOX_DIR = self._data_dir / "outbox"
        for d in (TEMP_DIR, OUTBOX_DIR):
            d.mkdir(parents=True, exist_ok=True)
            try:
                os.chmod(d, 0o700)
            except OSError:
                pass
        self._ob_token = self._outbox_token()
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
        """记住最近说话的会话，出码后就往这儿报到账。"""
        try:
            if getattr(event, "is_notice", False):
                return
            sid = getattr(getattr(event, "session", None), "sid", None)
            if not sid:
                return
            self._last_sid = sid
            # 记下来见过的会话，旁路投递只认这些：
            # 私聊直接记；群里必须叫到 bot 才记，免得 bot 在哪个群露过面就能被借去发消息
            if ":gm:" in sid and not getattr(event, "is_mentioned", False):
                return
            self._known_sids.add(sid)
            if len(self._known_sids) > 200:
                # 简单的有界化：留最近的 200 个
                for old_sid in list(self._known_sids)[: len(self._known_sids) - 200]:
                    self._known_sids.discard(old_sid)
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
            )
            request.system_prompt.append(Prompt(tip, name="beggar_tip", source="plugin"))
            try:
                request.user_prompt.append(Prompt(tip, name="beggar_tip_user", source="plugin", persist=False))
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
            },
        },
    )
    async def ds_topup_qr(self, event=None, amount: str = "", **_):
        try:
            # 框架会把消息事件当第一个位置参数传进来，顺手记下会话
            sid = ""
            try:
                sid = getattr(getattr(event, "session", None), "sid", None) or ""
                if sid:
                    self._last_sid = sid
            except Exception:
                pass
            res = await self._qr_with_reconcile(amount, sid)
            if not res.get("ok"):
                return res.get("msg") or "出码失败"

            # 图由插件自己发，免得模型忘了贴 file 标签
            sid = sid or self._last_sid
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

    def _remember_orphan(self, res: dict):
        """工具已被框架判定超时，但线程把单下成了 —— 补记进 orders，别留孤儿单。"""
        oid = str(res.get("order_id") or "")
        if not oid:
            return

        def _f(orders):
            if any(o.get("order_id") == oid for o in orders):
                return
            orders.append({
                "order_id": oid, "amount": str(res.get("amount") or ""),
                "method": str(res.get("method") or ""), "created_at": int(time.time()),
                "status": "CREATED", "url": str(res.get("url") or ""),
                "delivered": False, "sid": str(res.get("sid") or ""), "orphan": True,
            })

        self._edit_orders(_f)

    async def _qr_with_reconcile(self, amount: str, sid: str) -> dict:
        """下单丢进线程跑；工具调用被框架超时取消时，线程却还会把单下完，
        所以取消后要在回调里把结果补记下来，否则平台侧多一张没人知道的单。"""
        loop = asyncio.get_running_loop()
        fut = loop.run_in_executor(None, self._qr_core, amount, sid)
        state = {"aborted": False}

        def _after(f):
            if not state["aborted"]:
                return
            try:
                res = f.result()
            except Exception:
                logger.warning("[beggar] 被取消的下单线程抛了异常\n" + traceback.format_exc())
                return
            if not isinstance(res, dict) or not res.get("ok"):
                return
            logger.warning(
                f"[beggar] 工具已超时，但订单 {res.get('order_id')} 其实下成了"
                f"（{res.get('amount')} 元），已补记，下次同金额会复用这张"
            )
            try:
                self._remember_orphan(res)
            except Exception:
                logger.warning("[beggar] 补记孤儿单失败\n" + traceback.format_exc())

        fut.add_done_callback(_after)
        try:
            return await asyncio.shield(fut)
        except asyncio.CancelledError:
            state["aborted"] = True
            raise

    def _qr_core(self, amount: str, sid: str = "") -> dict:
        allowed = self._amounts()
        amount = str(amount or "").strip()
        if not amount:
            if not allowed:
                return {"ok": False, "msg": "配置里没有能用的金额档位，先去把档位填上喵"}
            amount = allowed[0]
        if amount not in allowed:
            return {"ok": False, "msg": f"金额 {amount} 不在允许的档位里（可选：{' / '.join(allowed)}）"}

        if not dsup.state_read().get("token"):
            return {"ok": False, "msg": "还没有登录态，先让我用 ds_login 登录一下"}

        # 有还没付的同金额旧单就复用，别又开一张让人犯迷糊
        reused = self._find_open_order(amount)
        if reused:
            show = self._render(reused["url"], amount, reused["order_id"],
                                reused.get("method") or "WECHAT")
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

        show = self._render(url, amount, order_id or "", method)

        if self._cfg("save_orders", True):
            try:
                self._append_order({
                    "order_id": order_id, "amount": amount, "method": method,
                    "created_at": int(time.time()), "status": "CREATED",
                    "fallback": bool(bd.get("fallback")), "url": url, "delivered": False,
                    "sid": sid,
                })
            except Exception:
                logger.warning("[beggar] 记订单失败\n" + traceback.format_exc())

        logger.info(f"[beggar] 已出码 {amount} 元 订单 {order_id} -> {show}")
        return {"ok": True, "amount": amount, "order_id": order_id,
                "png": show, "url": url, "method": method}

    def _render(self, url: str, amount: str, order_id: str, method: str = "WECHAT") -> str:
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
                method=method,
            )
        except Exception:
            logger.warning("[beggar] 海报没做出来，退回裸码\n" + traceback.format_exc())
            return str(qr_png)

    def _edit_orders(self, fn):
        """在锁里做 orders 的读-改-写；fn(orders) 就地改。"""
        with _STATE_LOCK:
            st = dsup.state_read()
            orders = st.get("orders") or []
            fn(orders)
            dsup.state_write(orders=orders[-50:])

    def _append_order(self, order: dict):
        with _STATE_LOCK:
            orders = dsup.state_read().get("orders") or []
            orders.append(order)
            dsup.state_write(orders=orders[-50:])

    def _mark_delivered(self, order_id: str):
        def _f(orders):
            for o in orders:
                if o.get("order_id") == order_id:
                    o["delivered"] = True
        try:
            self._edit_orders(_f)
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

    # ── 旁路：外部脚本投递订单，由插件发图并盯单 ──────────
    #
    # 旧版是「往 data/temp/beggar_pending 丢个 JSON 就行」，三个问题：
    #   1. data/temp 是所有组件共用的临时目录，而且正被 AsyncTempMonitor 当垃圾定时清掉；
    #   2. job 里的 sid 可以随便填 —— 任何能写该目录的东西都能借 bot 的身份私信任意会话；
    #   3. png 可以指向磁盘上任意图片 —— 等于一个任意文件读取/外发通道，text 也不限长。
    # 现在改成：插件自己数据目录下的 outbox（0700）、要安装令牌、只投给 bot 见过的会话、
    # 图片必须落在 outbox 或框架 temp 里并且校验文件魔数、文本截断。

    _IMG_MAGIC = (b"\x89PNG\r\n\x1a\n", b"\xff\xd8\xff", b"GIF87a", b"GIF89a", b"RIFF")
    _OUTBOX_MAX_BYTES = 8 * 1024 * 1024
    _OUTBOX_MAX_TEXT = 500

    def _outbox_token(self) -> str:
        """安装级令牌，首次使用时生成并和 token 一起存进 token.json（0600）。"""
        try:
            tok = str(dsup.state_read().get("outbox_token") or "")
        except Exception:
            tok = ""
        if not tok:
            tok = uuid.uuid4().hex + uuid.uuid4().hex[:8]
            try:
                dsup.state_write(outbox_token=tok)
            except Exception:
                logger.warning("[beggar] outbox 令牌落盘失败\n" + traceback.format_exc())
        return tok

    def _outbox_sids(self) -> set[str]:
        allow = set(self._known_sids)
        n = str(self._cfg("notify_session", "") or "").strip()
        if n:
            allow.add(n)
        return allow

    def _check_outbox_png(self, raw: str) -> str:
        """只接受 outbox / 框架 temp 内的、真的是图片的文件。"""
        if not raw:
            return ""
        try:
            p = Path(raw).resolve()
        except Exception:
            return ""
        roots = []
        for r in (OUTBOX_DIR, TEMP_DIR):
            try:
                roots.append(Path(r).resolve())
            except Exception:
                pass
        if not any(p.is_relative_to(r) for r in roots):
            logger.warning(f"[beggar] outbox 图片不在允许目录内，已忽略：{raw}")
            return ""
        if not p.is_file():
            return ""
        try:
            if p.stat().st_size > self._OUTBOX_MAX_BYTES:
                logger.warning(f"[beggar] outbox 图片超过 8MB，已忽略：{raw}")
                return ""
            with p.open("rb") as fh:
                head = fh.read(16)
        except OSError:
            return ""
        if not any(head.startswith(m) for m in self._IMG_MAGIC):
            logger.warning(f"[beggar] outbox 图片不是识别得到的格式，已忽略：{raw}")
            return ""
        return str(p)

    def _check_outbox_job(self, job) -> tuple[bool, str, dict]:
        """校验并归一化一条投递；返回 (ok, 原因, 归一化后的任务)。"""
        if not isinstance(job, dict):
            return False, "不是 JSON 对象", {}
        want = str(self._ob_token or "")
        if not want:
            # 令牌没生出来（比如数据目录不可写）就整条禁用，不能退化成「谁都能投」
            return False, "插件没有可用令牌，旁路已禁用", {}
        if not hmac.compare_digest(str(job.get("token") or ""), want):
            return False, "令牌不对", {}

        sid = str(job.get("sid") or "").strip() or self._last_sid
        if sid and sid not in self._outbox_sids() and not self._cfg("outbox_allow_any_sid", False):
            # 这条是重点：不让旁路变成「给任意会话发消息」的开关
            return False, f"目标会话 {sid} 不在白名单（先让那个会话说句话，或开 outbox_allow_any_sid）", {}

        text = str(job.get("text") or "").strip()
        if len(text) > self._OUTBOX_MAX_TEXT:
            text = text[: self._OUTBOX_MAX_TEXT]
        amount = str(job.get("amount") or "").strip()
        order_id = str(job.get("order_id") or "").strip()
        if not text:
            text = f"来啦，{amount} 元的码喵～扫完我马上报账"
        return True, "", {
            "sid": sid,
            "text": text,
            "png": self._check_outbox_png(str(job.get("png") or "")),
            "amount": amount,
            "order_id": order_id,
        }

    async def _handle_outbox_file(self, f: Path):
        # 先改名占位，避免重启或两个实例时同一条被发两遍
        tmp = f.with_suffix(f.suffix + ".work")
        try:
            os.replace(f, tmp)
        except OSError:
            return
        try:
            try:
                job = json.loads(tmp.read_text(encoding="utf-8"))
            except Exception:
                logger.warning(f"[beggar] outbox 里的 {f.name} 不是合法 JSON，丢弃")
                return
            ok, why, t = self._check_outbox_job(job)
            if not ok:
                logger.warning(f"[beggar] outbox 的 {f.name} 被拒：{why}")
                return
            chain = [Text(t["text"])]
            if t["png"]:
                chain.append(Image(t["png"]))
            if t["sid"]:
                try:
                    await self.ctx.send_message_chain(
                        session=t["sid"], chain=MessageChain(chain)
                    )
                except Exception:
                    logger.warning("[beggar] 旁路发图失败\n" + traceback.format_exc())
                    return
            if t["order_id"] and self._cfg("auto_report", True):
                task = asyncio.create_task(self._watch(t["order_id"], t["amount"], t["sid"]))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
        finally:
            tmp.unlink(missing_ok=True)

    async def _drain_outbox(self) -> int:
        """扫一遍 outbox，返回处理过的条数。"""
        if not OUTBOX_DIR.exists():
            return 0
        n = 0
        for f in sorted(OUTBOX_DIR.glob("*.json"))[:20]:
            await self._handle_outbox_file(f)
            n += 1
        return n

    async def _pending_loop(self):
        """每 3 秒扫一次 outbox。"""
        while True:
            try:
                await asyncio.sleep(3)
                await self._drain_outbox()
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
            try:
                s, p = await asyncio.to_thread(
                    dsup.call_auth, "POST", f"/api/v1/payments/{order_id}/capture"
                )
                ok, bc, bd, msg = dsup._biz(s, p)
                if bc == 2:
                    # 订单不属于当前登录用户：前端遇到这个码是立刻停轮询，这里也别干等到超时
                    logger.warning(f"[beggar] 订单 {order_id} 不属于当前账号（code 2），停止盯单")
                    self._mark(order_id, "UNKNOWN")
                    return
            except Exception:
                logger.debug("[beggar] 查单异常\n" + traceback.format_exc())
                await asyncio.sleep(interval)
                continue
            order = ((bd or {}).get("order") or {}) if ok else {}
            state = str(order.get("status") or "")
            if state == "SUCCESS" and not order.get("paid_at"):
                # DeepSeek 的 SUCCESS 有三种：微信/支付宝真到账、PayPal 在途单被后端提前标成功、
                # 赠金券激活。只有 paid_at 有值才是钱真进了罐子，其余都是假信号
                logger.info(f"[beggar] 订单 {order_id} 标了 SUCCESS 但没 paid_at，继续等")
                state = ""
            if state == "SUCCESS":
                bal = await self._balance_text()
                tail = f"，账上现在 {bal}" if bal else ""
                await self._notify(
                    sid,
                    f"[要饭插件] {amount} 元已经到账（订单 {order_id}）{tail}。"
                    "这是后台查到的到账事实，请结合此刻的聊天语境，像收到礼物那样诚恳道谢，"
                    "别说“已到账”“收款成功”这类收银员的话，也别复读这段字",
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
            await asyncio.sleep(interval)
        if not self._cfg("silent_expire", True):
            await self._notify(
                sid,
                f"[要饭插件] {amount} 元的订单 {order_id} 过了 {max(1, timeout // 60)} 分钟还没付款，已经作废。"
                "请用你的语气提一句，别复读这段字",
            )
        self._mark(order_id, "EXPIRED")
        logger.info(f"[beggar] 订单 {order_id} 超时未付")

    def _mark(self, order_id: str, state: str):
        def _f(orders):
            for o in orders:
                if o.get("order_id") == order_id:
                    o["status"] = state
                    o["checked_at"] = int(time.time())
        try:
            self._edit_orders(_f)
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

    # 数美对同一手机号的发码频次很敏感，短时间内反复发会把号码标成高风险，留个冷却
    _SMS_COOLDOWN = 300
    _last_sms_at = 0.0

    def _login_sync(self, code: str) -> str:
        code = str(code or "").strip()
        st0 = dsup.state_read()
        if not code and st0.get("token"):
            who = st0.get("email") or "已存 token"
            return "已经登录着了（" + str(who) + "），不用再登一次；token 要是过期了我自己会提示"

        email = str(self._cfg("email", "")).strip()
        password = str(self._cfg("password", "")).strip()
        mobile = str(self._cfg("mobile", "")).strip()
        area = str(self._cfg("area_code", "+86")).strip() or "+86"

        if code:
            if not mobile:
                return "配置里没填手机号，验证码登录走不通"
            out = dsup.sms_login(mobile, code, area_code=area)
            if out.get("ok"):
                try:
                    dsup.state_write(mobile=mobile, area_code=area)
                except Exception:
                    pass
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
            wait = self._SMS_COOLDOWN - (time.time() - DSTopupPlugin._last_sms_at)
            if wait > 0:
                return (
                    f"刚发过一条短信，还差 {int(wait)} 秒才到冷却结束；"
                    "要是没收到就把上一条的六位码给它带上 code 再调一次"
                )
            try:
                port = int(self._cfg("sms_port", 9222))
            except Exception:
                port = 9222
            try:
                dsup.sms_send(mobile, port=port, tries=4, verbose=False)
                DSTopupPlugin._last_sms_at = time.time()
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
        # password 一并存下，token 过期时 dsup.call_auth 里的 _relogin 才能自动续；
        # 不存的话每个工具都会在 token 到期那天开始报“没登录”，只能重新发短信
        dsup.state_write(
            token=token, device_id=device_id, email=email, password=password,
            user_id=user.get("id"), logged_in_at=int(time.time()),
        )
        logger.info(f"[beggar] 账密登录成功 user={user.get('id')}")
        return f"登录成功喵｜邮箱 {email}｜token 已存好，可以发码了"
