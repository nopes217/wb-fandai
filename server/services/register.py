"""WorkBuddy / CodeBuddy 账号注册客户端 + 批量注册调度。

## 结论先说：本仓库原本**没有**注册能力

`workbuddy2api` 与 `workbuddy-manager` 都只有 OAuth 扫码登录
（`/v2/plugin/auth/state`）。注册链路是这次从官方登录页
（`https://www.codebuddy.cn/login`，前端 bundle `index-CLzTwcUs.js`）里
逆向出来的，端点全部在 `auth-v2/realms/copilot/signin/*` 下：

    GET  /auth-v2/realms/copilot/signin/phone/login?platform=web
         → {session_state, request_id}
    POST /auth-v2/realms/copilot/signin/phone/sms
         {session_state, phone, captcha_ticket?, captcha_randstr?}
         → {status: ok|cooldown|captcha_required, request_id, retry_after?}
    POST /auth-v2/realms/copilot/signin/phone/verify
         {session_state, ticket?, phone, sms_code}
         → {status: ready_to_login|oneid_required|confirm_bind|account_select_required,
            ticket, ...}
    GET  /auth-v2/realms/copilot/signin/finalize
         ?ticket=&response_type=token&session_state=
         → {access_token, refresh_token, expires_in, enterprise_id, user_id, ...}

`finalize` 回来的就是 `auths/*.json` 需要的那套 token，直接落盘即可被上游加载。

## 实测过的三个坑（改代码前务必读）

1. **必须复用同一个 httpx.Client**。`session_state` 绑在服务端会话 cookie 上，
   换连接就报 `"session_state and phone are required"` —— 这行错误像是在说参数
   没传，实际是会话丢了，照着它调参数会一直 400。
2. **验证码不是每次都要，但连发几次一定会有**。同 IP 首发通常 `status=ok`，
   之后服务端回 `captcha_required` + `captcha_appid`，必须带腾讯验证码的
   `ticket/randstr` 才能继续。本模块把该状态**如实抛出**并记在任务上：要么人工
   过一次验证码、要么换出口 IP —— 不伪造验证码（那是完全另一条链路）。
3. **手机号要带 `+86`**。官方前端 `xu()` 的规则：不以 `+` 开头一律补 `+86`。

## 批量注册怎么落地

- 一批手机号 = 一批 `RegisterJob`，每条独立会话、独立失败，互不影响；
- 验证码由 `SmsCodeGetter` 提供，内置三种来源：
  `manual`（人工在面板里填）、`http`（GET 一个模板 URL，从 JSON/文本里取码）、
  `fixed`（固定码，只用于联调）；
- 拿到 token 后写 `auths/workbuddy-<uid>.json` 并触发上游热加载 —— 与扫码
  加号走同一条落盘与重载路径。

## 边界（写清楚，免得以为能凭空造号）

注册能否成功取决于腾讯侧的短信与风控：号码要能收码、IP 不能是被标记的机房段、
触发验证码时要能过。这套代码把**协议**打通了，能不能批量跑通取决于你给的
号码池与出口线路 —— 这不是代码能绕过去的部分。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx

from . import tencent

logger = logging.getLogger(__name__)

# ── 端点 ──────────────────────────────────────────────────────────
CN_BASE = 'https://www.codebuddy.cn'
GLOBAL_BASE = 'https://www.workbuddy.ai'

SIGNIN_LOGIN = '/auth-v2/realms/copilot/signin/phone/login'
SIGNIN_SMS = '/auth-v2/realms/copilot/signin/phone/sms'
SIGNIN_VERIFY = '/auth-v2/realms/copilot/signin/phone/verify'
SIGNIN_FINALIZE = '/auth-v2/realms/copilot/signin/finalize'

WEB_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)
STEP_TIMEOUT = 30.0
_PHONE_RE = re.compile(r'^\+?[0-9]{6,20}$')
_UID_RE = re.compile(r'[0-9A-Za-z_-]{1,80}')

_MAX_JOBS = 500
_JOB_TTL = 6 * 3600


class RegisterError(RuntimeError):
    """可预期的注册失败（带上游 error / error_description / HTTP 状态码）。"""

    def __init__(self, message: str, *, status: int = 0, payload: dict | None = None) -> None:
        self.status = status
        self.payload = payload or {}
        super().__init__(message)


class CaptchaRequired(RegisterError):
    """服务端要求人机验证：调用方需带 ticket/randstr 重试，或换出口 IP。"""

    def __init__(self, captcha_appid: str = '', request_id: str = '') -> None:
        self.captcha_appid = captcha_appid
        self.request_id = request_id
        super().__init__(
            '腾讯要求人机验证（captcha_required）：请完成验证码后带 ticket/randstr 重试，'
            '或更换出口 IP / 等待冷却',
            payload={'captcha_appid': captcha_appid, 'request_id': request_id},
        )


def normalize_phone(raw: str) -> str:
    phone = (raw or '').strip().replace(' ', '').replace('-', '')
    if not phone:
        raise RegisterError('手机号为空')
    if not phone.startswith('+'):
        phone = '+86' + phone.lstrip('0')
    if not _PHONE_RE.match(phone):
        raise RegisterError(f'手机号形态不合法：{raw!r}')
    return phone


def mask_phone(phone: str) -> str:
    if len(phone) <= 7:
        return phone[:2] + '****'
    return phone[:3] + '****' + phone[-4:]


def _jwt_uid(token: str) -> str:
    """从 access_token（JWT）里取 uid —— finalize 若没回 user_id 时兜底。"""
    try:
        parts = token.split('.')
        if len(parts) < 2:
            return ''
        pad = '=' * (-len(parts[1]) % 4)
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + pad))
        for k in ('uid', 'user_id', 'userId', 'sub'):
            v = payload.get(k)
            if isinstance(v, str) and _UID_RE.fullmatch(v):
                return v
    except Exception:  # noqa: BLE001
        pass
    return ''


# ── 会话 ──────────────────────────────────────────────────────────
@dataclass
class RegisterSession:
    """一条注册会话：一个手机号从发码到拿到 token 的全过程。"""

    phone: str
    realm: str = 'cn'
    session_state: str = ''
    captcha_ticket: str = ''
    captcha_randstr: str = ''
    sms_request_id: str = ''
    ticket: str = ''
    status: str = 'new'
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    client: httpx.Client | None = None
    last_error: str = ''
    result: dict[str, Any] = field(default_factory=dict)

    def ensure_client(self) -> httpx.Client:
        if self.client is None:
            base = GLOBAL_BASE if self.realm == 'global' else CN_BASE
            self.client = httpx.Client(
                base_url=base,
                headers={
                    'User-Agent': WEB_UA,
                    'Accept': 'application/json, text/plain, */*',
                    'Accept-Language': 'zh-CN',
                    'Content-Type': 'application/json',
                    'Referer': f'{base}/login',
                    'Origin': base,
                },
                timeout=STEP_TIMEOUT,
                follow_redirects=True,
                trust_env=True,
            )
        return self.client

    def close(self) -> None:
        if self.client is not None:
            try:
                self.client.close()
            finally:
                self.client = None

    def touch(self) -> None:
        self.updated_at = time.time()

    # ── 步骤 ────────────────────────────────────────────────────
    def start(self) -> dict:
        c = self.ensure_client()
        data = _json_or_error(c.get(SIGNIN_LOGIN, params={'platform': 'web'}),
                              '发起注册会话')
        ss = str(data.get('session_state') or '').strip()
        if not ss:
            raise RegisterError('登录接口没返回 session_state', payload=data)
        self.session_state = ss
        self.status = 'session_started'
        self.touch()
        return {'session_state': ss, 'request_id': data.get('request_id', '')}

    def send_sms(self, captcha_ticket: str = '', captcha_randstr: str = '') -> dict:
        if not self.session_state:
            self.start()
        c = self.ensure_client()
        body: dict[str, Any] = {'session_state': self.session_state, 'phone': self.phone}
        if captcha_ticket:
            body['captcha_ticket'] = captcha_ticket
            body['captcha_randstr'] = captcha_randstr
            self.captcha_ticket = captcha_ticket
            self.captcha_randstr = captcha_randstr
        data = _json_or_error(c.post(SIGNIN_SMS, json=body), '发送短信验证码')
        status = str(data.get('status') or '')
        self.sms_request_id = str(data.get('request_id') or '')
        if status == 'captcha_required':
            self.status = 'captcha_required'
            self.touch()
            raise CaptchaRequired(str(data.get('captcha_appid') or ''),
                                  str(data.get('request_id') or ''))
        if status not in ('ok', 'cooldown'):
            raise RegisterError(f'未知的短信状态：{status}', payload=data)
        self.status = 'sms_sent'
        self.touch()
        return {'status': status, 'request_id': self.sms_request_id,
                'retry_after': data.get('retry_after')}

    def verify(self, sms_code: str, ticket: str = '') -> dict:
        c = self.ensure_client()
        body: dict[str, Any] = {
            'session_state': self.session_state,
            'phone': self.phone,
            'sms_code': str(sms_code or '').strip(),
        }
        if ticket:
            body['ticket'] = ticket
        data = _json_or_error(c.post(SIGNIN_VERIFY, json=body), '校验短信验证码')
        self.status = str(data.get('status') or 'verified')
        if data.get('ticket'):
            self.ticket = str(data['ticket'])
        self.touch()
        return data

    def finalize(self) -> dict:
        if not self.ticket:
            raise RegisterError('缺少 ticket，无法换取 token')
        c = self.ensure_client()
        data = _json_or_error(c.get(SIGNIN_FINALIZE, params={
            'ticket': self.ticket,
            'response_type': 'token',
            'session_state': self.session_state,
        }), '换取访问令牌')
        access = str(data.get('access_token') or '')
        if not access:
            raise RegisterError('finalize 未返回 access_token', payload=data)
        expires_in = int(data.get('expires_in') or 3600)
        uid = ''
        for k in ('user_id', 'uid', 'userId', 'unique_user_id'):
            v = data.get(k)
            if isinstance(v, str) and _UID_RE.fullmatch(v):
                uid = v
                break
        if not uid:
            uid = _jwt_uid(access)
        self.result = {
            'uid': uid,
            'access_token': access,
            'refresh_token': str(data.get('refresh_token') or ''),
            'expires_at': int(time.time()) + expires_in,
            'enterprise_id': str(data.get('enterprise_id') or ''),
            'nickname': str(data.get('display_name') or data.get('nickname') or ''),
            'realm': self.realm,
            'phone': self.phone,
        }
        self.status = 'token_ready'
        self.touch()
        return self.result


def _json_or_error(resp: httpx.Response, what: str) -> dict:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        raise RegisterError(
            f'{what}失败：HTTP {resp.status_code}，响应不是 JSON（{resp.text[:120]!r}）',
            status=resp.status_code) from None
    if not isinstance(data, dict):
        raise RegisterError(f'{what}失败：响应不是对象', status=resp.status_code)
    if resp.status_code >= 400 or data.get('error'):
        msg = (data.get('error_description') or data.get('error_msg')
               or data.get('error') or f'HTTP {resp.status_code}')
        raise RegisterError(f'{what}失败：{msg}', status=resp.status_code, payload=data)
    return data


# ── 验证码来源 ────────────────────────────────────────────────────
SmsCodeGetter = Callable[[RegisterSession], Awaitable[str]]


def make_http_code_getter(url_template: str, *, timeout: float = 120.0,
                          interval: float = 2.0) -> SmsCodeGetter:
    """从 HTTP 接口取验证码（接码平台 / 自建短信转发）。

    `url_template` 支持占位符 `{phone}`、`{session}`。响应支持 JSON（自动找
    code/sms_code 等字段）或纯文本（取第一串 4-8 位数字）。一直轮询到超时。
    """

    async def getter(session: RegisterSession) -> str:
        deadline = time.time() + timeout
        url = (url_template.replace('{phone}', session.phone)
               .replace('{session}', session.session_state))
        async with httpx.AsyncClient(timeout=15, trust_env=True) as client:
            while time.time() < deadline:
                try:
                    r = await client.get(url)
                    code = _extract_code(r)
                    if code:
                        return code
                except Exception as exc:  # noqa: BLE001
                    logger.debug('取码失败（继续等）：%s', exc)
                await asyncio.sleep(interval)
        raise RegisterError(f'等待短信验证码超时（{int(timeout)}s）')

    return getter


def make_fixed_code_getter(code: str) -> SmsCodeGetter:
    async def getter(_session: RegisterSession) -> str:
        return code
    return getter


def _extract_code(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        data = None
    if isinstance(data, dict):
        got = _extract_code_dict(data)
        if got:
            return got
        for v in data.values():
            if isinstance(v, dict):
                got = _extract_code_dict(v)
                if got:
                    return got
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, dict):
                got = _extract_code_dict(item)
                if got:
                    return got
    m = re.search(r'\b([0-9]{4,8})\b', resp.text or '')
    return m.group(1) if m else ''


def _extract_code_dict(d: dict) -> str:
    for k in ('code', 'sms_code', 'smsCode', 'code_text', 'verify_code'):
        v = d.get(k)
        if isinstance(v, str) and re.fullmatch(r'[0-9]{4,8}', v.strip()):
            return v.strip()
    return ''


# ── 批量任务 ──────────────────────────────────────────────────────
@dataclass
class RegisterJob:
    id: str
    phone: str
    status: str = 'queued'      # queued/running/success/failed/captcha
    message: str = ''
    uid: str = ''
    file: str = ''
    created_at: float = field(default_factory=time.time)
    updated_at: float = field(default_factory=time.time)
    session_id: str = ''
    captcha_appid: str = ''
    task: asyncio.Task | None = None

    def public(self) -> dict:
        return {
            'id': self.id,
            'phone': mask_phone(self.phone),
            'status': self.status,
            'message': self.message,
            'uid': self.uid,
            'file': self.file,
            'created_at': int(self.created_at),
            'updated_at': int(self.updated_at),
            'session_id': self.session_id,
            'captcha_appid': self.captcha_appid,
        }


_jobs: dict[str, RegisterJob] = {}
_sessions: dict[str, RegisterSession] = {}
_batch_lock = asyncio.Lock()


def _prune() -> None:
    cutoff = time.time() - _JOB_TTL
    for jid in [j for j, job in _jobs.items() if job.updated_at < cutoff]:
        _jobs.pop(jid, None)
    for sid in [s for s, sess in _sessions.items() if sess.updated_at < cutoff]:
        _sessions.pop(sid, None).close()
    while len(_jobs) > _MAX_JOBS:
        oldest = min(_jobs.values(), key=lambda j: j.updated_at)
        _jobs.pop(oldest.id, None)


def list_jobs() -> list[dict]:
    _prune()
    return [j.public() for j in sorted(_jobs.values(),
                                       key=lambda j: j.created_at, reverse=True)]


def get_session(session_id: str) -> RegisterSession | None:
    return _sessions.get(session_id)


def new_session(phone: str, realm: str = 'cn') -> tuple[str, RegisterSession]:
    """手动分步注册用：建一条会话，返回 session_id（前端拿它继续发码 / 提交验证码）。"""
    sess = RegisterSession(phone=normalize_phone(phone), realm=realm)
    sid = uuid.uuid4().hex
    _sessions[sid] = sess
    return sid, sess


async def run_job(job: RegisterJob, code_getter: SmsCodeGetter,
                  *, auth_dir: Path, realm: str = 'cn',
                  max_wait: float = 300.0) -> None:
    """执行单条注册：发码 → 等码 → verify → finalize → 落盘。"""
    job.status = 'running'
    job.updated_at = time.time()
    sess = RegisterSession(phone=job.phone, realm=realm)
    sid = uuid.uuid4().hex
    _sessions[sid] = sess
    job.session_id = sid
    try:
        sess.start()
        sess.send_sms()
        job.message = '短信已发送，等待验证码'
        job.updated_at = time.time()
        code = await code_getter(sess)
        deadline = time.time() + max_wait
        while True:
            try:
                v = sess.verify(code)
                break
            except RegisterError as exc:
                if _is_account_not_ready(exc) and time.time() < deadline:
                    await asyncio.sleep(1.0)
                    continue
                raise
        status = str(v.get('status') or '')
        if status != 'ready_to_login':
            job.status = 'failed'
            job.message = (f'该手机号走的是「{status}」分支'
                           '（已注册 / 多企业 / 需换绑），本工具只处理新号注册')
            job.updated_at = time.time()
            return
        result = sess.finalize()
        uid = str(result.get('uid') or '')
        if not uid:
            raise RegisterError('拿到 token 但解不出 uid，无法命名账号文件')
        filename, existed = tencent.write_auth_file(result, auth_dir, allow_overwrite=False)
        job.status = 'success'
        job.uid = uid
        job.file = filename
        job.message = '该账号此前已存在，凭证已更新' if existed else '注册成功并已写入账号池'
        job.updated_at = time.time()
        from . import reload  # noqa: PLC0415
        reload.request_reload_or_restart(uid)
        logger.info('批量注册成功 %s → %s', mask_phone(job.phone), filename)
    except CaptchaRequired as exc:
        job.status = 'captcha'
        job.captcha_appid = exc.captcha_appid
        job.message = str(exc)
        job.updated_at = time.time()
    except Exception as exc:  # noqa: BLE001
        job.status = 'failed'
        job.message = str(exc)
        job.updated_at = time.time()
        logger.warning('批量注册失败 %s：%s', mask_phone(job.phone), exc)
    finally:
        sess.close()


def _is_account_not_ready(exc: RegisterError) -> bool:
    return (exc.status == 409
            and str((exc.payload or {}).get('errno') or '') == 'account_not_ready')


async def submit_batch(phones: list[str], code_getter: SmsCodeGetter, *,
                       auth_dir: Path, realm: str = 'cn',
                       concurrency: int = 2) -> list[dict]:
    """提交一批注册任务（后台执行，立即返回任务列表）。"""
    async with _batch_lock:
        _prune()
        created: list[RegisterJob] = []
        for raw in phones:
            try:
                phone = normalize_phone(raw)
            except RegisterError:
                continue
            job = RegisterJob(id=uuid.uuid4().hex[:12], phone=phone)
            _jobs[job.id] = job
            created.append(job)
        sem = asyncio.Semaphore(max(1, min(concurrency, 10)))

        async def worker(j: RegisterJob) -> None:
            async with sem:
                await run_job(j, code_getter, auth_dir=auth_dir, realm=realm)

        for j in created:
            j.task = asyncio.create_task(worker(j))
        return [j.public() for j in created]


def stats() -> dict:
    _prune()
    out = {'total': len(_jobs), 'queued': 0, 'running': 0,
           'success': 0, 'failed': 0, 'captcha': 0}
    for j in _jobs.values():
        out[j.status] = out.get(j.status, 0) + 1
    return out
