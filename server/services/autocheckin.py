"""自动签到：按配置的时刻，定时把所有账号的每日签到跑一遍。

## 与已有两套签到的关系（先读这段，别重复造轮子）

1. **上游 workbuddy2api 自带签到**（config.json `schedule.checkin_hours`，
   默认 9/21 点）。它只打日志、没有可触发的 HTTP 接口，成功时静默。
2. **管理端「每日任务计划」**（services/dailyplan.py）里也有一项 `checkin`，
   默认关闭，属于「面板自己的调度器」。
3. 本模块是**独立的自动签到调度器**：默认开启、时刻可配、每次执行都落
   `checkin_logs` 并保留历史，用来补上「上游签到看不见、面板计划默认关」
   这两个缺口。

三套同时开不会出错（腾讯对重复签到回 10001，按幂等成功处理），但会多打
无意义的请求。界面上会提示「上游已自带签到，可只保留一套」。

## 时间语义

- `hours`：每天要跑的整点列表（0-23），默认 [9, 21]。
- `minute`：每个整点后的第几分钟触发（0-59），默认 5 —— 错开上游 9:00
  的整点签到，避免同一秒撞车。
- 同一小时只跑一次：用 `YYYY-MM-DD-HH` 作为去重键，存在设置里。服务重启
  不会重复跑；手动「立即签到」不受去重键限制（但会受运行锁限制）。
- 补跑：服务在目标时刻没运行（关机 / 重启）时，**不会**在启动后补跑当天
  已经过去的小时。签到是当日有效，补跑意义不大，且可能和上游撞车；需要
  立即签一次就点「立即签到」。
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from .. import db

logger = logging.getLogger(__name__)

_KEY = 'auto_checkin'
_DEFAULTS: dict[str, Any] = {
    'enabled': True,
    'hours': [9, 21],
    'minute': 5,
    'retry': 1,
    'last_run': '',
    'history': [],
}
_HISTORY_MAX = 30
_TICK_SECONDS = 30
_loop_task: asyncio.Task | None = None
_run_lock = asyncio.Lock()


def _normalise(raw: object) -> dict[str, Any]:
    """把库里的值收敛为合法设置；坏值逐项回退默认，不让调度器崩。"""
    cfg = {k: (list(v) if isinstance(v, list) else v) for k, v in _DEFAULTS.items()}
    if not isinstance(raw, dict):
        return cfg
    if isinstance(raw.get('enabled'), bool):
        cfg['enabled'] = raw['enabled']
    hours = raw.get('hours')
    if isinstance(hours, list):
        clean = sorted({int(h) for h in hours
                        if isinstance(h, int) and not isinstance(h, bool) and 0 <= h <= 23})
        if clean:
            cfg['hours'] = clean
    minute = raw.get('minute')
    if isinstance(minute, int) and not isinstance(minute, bool) and 0 <= minute <= 59:
        cfg['minute'] = minute
    retry = raw.get('retry')
    if isinstance(retry, int) and not isinstance(retry, bool) and 0 <= retry <= 5:
        cfg['retry'] = retry
    if isinstance(raw.get('last_run'), str):
        cfg['last_run'] = raw['last_run']
    hist = raw.get('history')
    if isinstance(hist, list):
        cfg['history'] = [h for h in hist if isinstance(h, dict)][-_HISTORY_MAX:]
    return cfg


def get_settings() -> dict[str, Any]:
    return _normalise(db.get_setting(_KEY))


def set_settings(body: object) -> dict[str, Any]:
    """保存设置。字段缺省时保持原值（PATCH 语义）。"""
    if not isinstance(body, dict):
        raise TypeError('body 必须是对象')
    cfg = get_settings()
    if 'enabled' in body:
        if not isinstance(body['enabled'], bool):
            raise TypeError('enabled 必须是布尔值')
        cfg['enabled'] = body['enabled']
    if 'hours' in body:
        hours = body['hours']
        if not isinstance(hours, list) or not hours:
            raise ValueError('hours 必须是非空数组')
        clean: list[int] = []
        for h in hours:
            if isinstance(h, bool) or not isinstance(h, int) or not 0 <= h <= 23:
                raise ValueError('hours 里每个值必须是 0-23 的整数')
            if h not in clean:
                clean.append(h)
        cfg['hours'] = sorted(clean)
    if 'minute' in body:
        m = body['minute']
        if isinstance(m, bool) or not isinstance(m, int) or not 0 <= m <= 59:
            raise ValueError('minute 必须是 0-59 的整数')
        cfg['minute'] = m
    if 'retry' in body:
        r = body['retry']
        if isinstance(r, bool) or not isinstance(r, int) or not 0 <= r <= 5:
            raise ValueError('retry 必须是 0-5 的整数')
        cfg['retry'] = r
    db.set_setting(_KEY, cfg)
    return cfg


def _stamp(now: int) -> str:
    lt = time.localtime(now)
    return f'{lt.tm_year:04d}-{lt.tm_mon:02d}-{lt.tm_mday:02d}-{lt.tm_hour:02d}'


def is_due(cfg: dict[str, Any] | None = None, now: int | None = None) -> bool:
    """现在是否该跑：已启用、当前小时在列表里、已过分针、本小时没跑过。"""
    cfg = get_settings() if cfg is None else _normalise(cfg)
    if not cfg['enabled']:
        return False
    now = int(time.time()) if now is None else now
    lt = time.localtime(now)
    if lt.tm_hour not in cfg['hours']:
        return False
    if lt.tm_min < cfg['minute']:
        return False
    return cfg['last_run'] != _stamp(now)


def _mark_ran(stamp: str) -> None:
    cfg = get_settings()
    cfg['last_run'] = stamp
    db.set_setting(_KEY, cfg)


def _push_history(entry: dict[str, Any]) -> None:
    cfg = get_settings()
    hist = list(cfg.get('history') or [])
    hist.append(entry)
    cfg['history'] = hist[-_HISTORY_MAX:]
    db.set_setting(_KEY, cfg)


def _next_run(cfg: dict[str, Any], now: int | None = None) -> int | None:
    """下一次触发的 epoch 秒（用于界面展示）；无启用时刻返回 None。"""
    if not cfg.get('enabled') or not cfg.get('hours'):
        return None
    now = int(time.time()) if now is None else now
    lt = time.localtime(now)
    base = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
    candidates: list[int] = []
    for day in range(0, 3):
        for h in cfg['hours']:
            ts = base + day * 86400 + h * 3600 + cfg['minute'] * 60
            if ts > now:
                candidates.append(int(ts))
    return min(candidates) if candidates else None


async def run_once(trigger: str = 'manual') -> dict[str, Any]:
    """执行一轮全量签到，返回汇总。同一时间只允许一轮。"""
    if _run_lock.locked():
        return {'ok': False, 'busy': True, 'message': '已有一轮自动签到正在执行'}
    async with _run_lock:
        started = int(time.time())
        # 延迟导入避免与 routers.accounts 形成循环依赖
        from ..routers import accounts as accounts_router  # noqa: PLC0415
        from .. import upstreamsvc  # noqa: PLC0415

        groups = []
        for g in upstreamsvc.list_upstreams():
            if str(g.get('auth_dir') or '').strip():
                groups.append(g)
        if not groups:
            entry = {
                'ts': started, 'trigger': trigger, 'ok': False,
                'message': '没有配置本地账号目录的分组，无可执行对象',
                'total': 0, 'succeeded': 0, 'already': 0, 'failed': 0,
            }
            _push_history(entry)
            return entry

        total = succeeded = already = skipped = failed = 0
        parts: list[str] = []
        for g in groups:
            attempt = 0
            last_exc: Exception | None = None
            out: dict[str, Any] | None = None
            while attempt <= get_settings()['retry']:
                try:
                    out = await accounts_router.checkin_all(
                        upstream_id=g.get('id'), source='auto-schedule',
                        user={'role': 'admin'})
                    last_exc = None
                    break
                except Exception as exc:  # noqa: BLE001
                    last_exc = exc
                    attempt += 1
                    if attempt <= get_settings()['retry']:
                        await asyncio.sleep(5 * attempt)
            if out is None:
                failed += 1
                parts.append(f"{g['name']}：执行失败（{last_exc}）")
                continue
            t = int(out.get('total') or 0)
            s = int(out.get('succeeded') or 0)
            a = int(out.get('already') or 0)
            k = int(out.get('skipped') or 0)
            total += t
            succeeded += s
            already += a
            skipped += k
            failed += max(0, t - s)
            parts.append(f"{g['name']} {s}/{t}" + (f"（{a} 已签）" if a else ''))

        ok = failed == 0
        message = '签到 ' + (f'{succeeded}/{total} 成功' if total else '无账号可签')
        if already:
            message += f'，{already} 个今日已签'
        if skipped:
            message += f'，{skipped} 个不适用'
        if len(groups) > 1:
            message += '（' + '；'.join(parts) + '）'
        entry = {
            'ts': started,
            'trigger': trigger,
            'ok': ok,
            'message': message,
            'total': total,
            'succeeded': succeeded,
            'already': already,
            'skipped': skipped,
            'failed': failed,
        }
        _push_history(entry)
        logger.info('自动签到[%s]：%s', trigger, message)
        return entry


async def _loop() -> None:
    await asyncio.sleep(15)
    while True:
        try:
            cfg = get_settings()
            if is_due(cfg):
                stamp = _stamp(int(time.time()))
                # 先记去重键再跑：即使执行中途抛错，也不会在同一小时里
                # 每 30 秒重试一次把日志刷满。
                _mark_ran(stamp)
                logger.info('自动签到触发：%s 点档', time.localtime().tm_hour)
                try:
                    await run_once('auto')
                except Exception as exc:  # noqa: BLE001
                    logger.warning('自动签到执行异常：%s', exc)
                    _push_history({
                        'ts': int(time.time()), 'trigger': 'auto', 'ok': False,
                        'message': f'执行异常：{exc}', 'total': 0,
                        'succeeded': 0, 'already': 0, 'failed': 0,
                    })
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning('自动签到巡检异常：%s', exc)
        await asyncio.sleep(_TICK_SECONDS)


def start_scheduler() -> bool:
    global _loop_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return False
    if _loop_task is None or _loop_task.done():
        _loop_task = loop.create_task(_loop())
    return True


def stop_scheduler() -> None:
    global _loop_task
    if _loop_task and not _loop_task.done():
        _loop_task.cancel()
