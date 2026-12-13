"""注册相关接口：批量注册、注册任务查询、自动签到设置与手动触发。

两种注册用法：

**A. 批量（一条请求跑一批手机号）**
    POST /api/register/batch
    {"phones": ["13800000001", ...],
     "realm": "cn",
     "concurrency": 2,
     "code_source": {"type": "http", "url": "http://.../sms?phone={phone}"}}
    → 立即返回任务列表；后台逐条跑，用 GET /api/register/jobs 看进度。

**B. 手动分步（一条一条来，验证码人工填）**
    POST /api/register/session      {"phone": "...", "realm": "cn"}  → session_id
    POST /api/register/session/sms  {"session_id": "...", "captcha_ticket": "", "captcha_randstr": ""}
    POST /api/register/session/verify {"session_id": "...", "sms_code": "123456"}
    → 成功后自动 finalize + 落盘，直接返回账号文件

自动签到：
    GET  /api/auto-checkin          读设置（含下次触发时间、最近 30 次历史）
    PUT  /api/auto-checkin          改设置（enabled / hours / minute / retry）
    POST /api/auto-checkin/run      立即跑一轮
"""
from __future__ import annotations

import time

from fastapi import APIRouter, Body, Depends, HTTPException, Query

from .. import security, upstreamsvc
from ..services import autocheckin, register

router = APIRouter(prefix='/api', tags=['register'])


def _auth_dir(upstream_id: int | None) -> tuple[dict, 'Path']:
    """取目标分组的账号目录（与 accounts._require_dir 同一口径）。"""
    from pathlib import Path  # noqa: PLC0415

    if not isinstance(upstream_id, int) or upstream_id == 0:
        group = upstreamsvc.default_upstream()
    else:
        group = upstreamsvc.get_upstream(upstream_id)
        if group is None:
            raise HTTPException(status_code=404, detail='分组不存在（可能已被删除）')
    raw = str(group.get('auth_dir') or '').strip()
    if not raw:
        raise HTTPException(
            status_code=409,
            detail=(f"分组「{group['name']}」没有配置本地账号目录，"
                    "无法把注册结果写入账号池"),
        )
    return group, Path(raw)


@router.get('/register/jobs')
def register_jobs(user: dict = Depends(security.require_admin)) -> dict:
    """列出注册任务（最近的在前）。"""
    return {'jobs': register.list_jobs(), 'stats': register.stats()}


@router.post('/register/batch')
async def register_batch(
    body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """批量注册：一条请求提交一批手机号，后台逐条执行。

    `code_source` 三种：
      - {"type": "http", "url": "http://host/sms?phone={phone}", "timeout": 120}
      - {"type": "fixed", "code": "123456"}            （仅联调）
      - {"type": "manual"}                             会卡在「等待验证码」，
                                                         需要用 /register/jobs 看到
                                                         captcha 后走单条会话补码
    """
    phones = body.get('phones')
    if not isinstance(phones, list) or not phones:
        raise HTTPException(status_code=400, detail='phones 必须是非空数组')
    if len(phones) > 200:
        raise HTTPException(status_code=400, detail='单批最多 200 个手机号')
    realm = 'global' if str(body.get('realm') or 'cn').strip().lower() == 'global' else 'cn'
    concurrency = body.get('concurrency', 2)
    if isinstance(concurrency, bool) or not isinstance(concurrency, int) or not 1 <= concurrency <= 10:
        raise HTTPException(status_code=400, detail='concurrency 必须是 1-10 的整数')
    src = body.get('code_source') or {'type': 'http'}
    if not isinstance(src, dict):
        raise HTTPException(status_code=400, detail='code_source 必须是对象')
    kind = str(src.get('type') or 'http').lower()
    if kind == 'http':
        url = str(src.get('url') or '')
        if not url.startswith(('http://', 'https://')):
            raise HTTPException(status_code=400, detail='code_source.url 必须是 http(s) 地址')
        timeout = src.get('timeout', 120)
        if not isinstance(timeout, (int, float)) or timeout <= 0 or timeout > 600:
            raise HTTPException(status_code=400, detail='code_source.timeout 必须是 0-600 秒')
        getter = register.make_http_code_getter(url, timeout=float(timeout))
    elif kind == 'fixed':
        code = str(src.get('code') or '')
        if not code:
            raise HTTPException(status_code=400, detail='code_source.code 不能为空')
        getter = register.make_fixed_code_getter(code)
    else:
        raise HTTPException(
            status_code=400,
            detail='code_source.type 只支持 http / fixed；manual 请用 /api/register/session 单条流程',
        )
    group, auth_dir = _auth_dir(upstream_id)
    jobs = await register.submit_batch(
        [str(p) for p in phones], getter,
        auth_dir=auth_dir, realm=realm, concurrency=concurrency,
    )
    if not jobs:
        raise HTTPException(status_code=400, detail='没有合法的手机号（需为 6-20 位数字，可带 +区号）')
    security.audit(user, 'register.batch', group['name'],
                   f'提交 {len(jobs)} 个手机号批量注册', ip='')
    return {'jobs': jobs, 'count': len(jobs), 'group': group['name']}


@router.post('/register/session')
def register_session_start(
    body: dict = Body(...),
    user: dict = Depends(security.require_admin),
) -> dict:
    """单条注册第一步：建会话并发送短信。返回 session_id。"""
    phone = str(body.get('phone') or '').strip()
    realm = 'global' if str(body.get('realm') or 'cn').strip().lower() == 'global' else 'cn'
    try:
        sid, sess = register.new_session(phone, realm)
        sess.start()
        info = sess.send_sms(
            str(body.get('captcha_ticket') or ''),
            str(body.get('captcha_randstr') or ''),
        )
    except register.CaptchaRequired as exc:
        raise HTTPException(status_code=409, detail={
            'message': str(exc),
            'captcha_appid': exc.captcha_appid,
            'need_captcha': True,
        }) from exc
    except register.RegisterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'session_id': sid, 'phone': register.mask_phone(sess.phone), **info}


@router.post('/register/session/sms')
def register_session_sms(
    body: dict = Body(...),
    user: dict = Depends(security.require_admin),
) -> dict:
    """单条注册重发短信（可带验证码 ticket / randstr）。"""
    sid = str(body.get('session_id') or '')
    sess = register.get_session(sid)
    if sess is None:
        raise HTTPException(status_code=404, detail='会话不存在或已过期，请重新发起')
    try:
        info = sess.send_sms(
            str(body.get('captcha_ticket') or ''),
            str(body.get('captcha_randstr') or ''),
        )
    except register.CaptchaRequired as exc:
        raise HTTPException(status_code=409, detail={
            'message': str(exc),
            'captcha_appid': exc.captcha_appid,
            'need_captcha': True,
        }) from exc
    except register.RegisterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {'session_id': sid, **info}


@router.post('/register/session/verify')
def register_session_verify(
    body: dict = Body(...),
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_admin),
) -> dict:
    """单条注册第二步：提交短信验证码 → 换 token → 写入账号池。"""
    sid = str(body.get('session_id') or '')
    code = str(body.get('sms_code') or '').strip()
    if not code:
        raise HTTPException(status_code=400, detail='sms_code 不能为空')
    sess = register.get_session(sid)
    if sess is None:
        raise HTTPException(status_code=404, detail='会话不存在或已过期，请重新发起')
    group, auth_dir = _auth_dir(upstream_id)
    try:
        v = sess.verify(code, str(body.get('ticket') or ''))
        status = str(v.get('status') or '')
        if status != 'ready_to_login':
            return {
                'ok': False,
                'status': status,
                'message': (f'该手机号走的是「{status}」分支'
                            '（已注册 / 多企业 / 需换绑），本工具只处理新号注册'),
                'detail': v,
            }
        result = sess.finalize()
        if not result.get('uid'):
            raise register.RegisterError('拿到 token 但解不出 uid，无法命名账号文件')
        filename, existed = register.tencent.write_auth_file(result, auth_dir)
    except register.RegisterError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    finally:
        sess.close()
    from ..services import reload  # noqa: PLC0415
    reload.request_reload_or_restart(str(result['uid']))
    security.audit(user, 'register.session', group['name'],
                   f"注册账号 uid={str(result['uid'])[:8]}…", ip='')
    return {
        'ok': True,
        'uid': result['uid'],
        'file': filename,
        'updated': existed,
        'realm': result['realm'],
    }


# ── 自动签到 ──────────────────────────────────────────────────────
@router.get('/auto-checkin')
def auto_checkin_get(user: dict = Depends(security.current_user)) -> dict:
    cfg = autocheckin.get_settings()
    return {
        **cfg,
        'next_run': autocheckin._next_run(cfg),
        'now': int(time.time()),
        'running': autocheckin._run_lock.locked(),
    }


@router.put('/auto-checkin')
def auto_checkin_put(
    body: dict = Body(...),
    user: dict = Depends(security.require_session_admin),
) -> dict:
    try:
        cfg = autocheckin.set_settings(body)
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    security.audit(user, 'auto_checkin.update', '', f"enabled={cfg['enabled']}", ip='')
    return {**cfg, 'next_run': autocheckin._next_run(cfg), 'now': int(time.time()),
            'running': autocheckin._run_lock.locked()}


@router.post('/auto-checkin/run')
async def auto_checkin_run(user: dict = Depends(security.require_admin)) -> dict:
    """立即跑一轮签到（与定时执行共用运行锁，不会并发打腾讯接口）。"""
    out = await autocheckin.run_once('manual')
    security.audit(user, 'auto_checkin.run', '', str(out.get('message') or ''), ip='')
    return out
