'use client';

import {useCallback, useEffect, useState} from 'react';
import {CalendarCheck, Loader2, Play, Save} from 'lucide-react';

import {autoCheckinApi, errText} from '@/lib/api';
import type {AutoCheckinConfig} from '@/lib/types';
import {fmtDateTime} from '@/lib/format';
import {notify} from '@/lib/toast';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Badge} from '@/components/ui/badge';
import {Switch} from '@/components/ui/switch';

/**
 * 「自动签到」设置卡（账号页顶部）。
 *
 * 与已有两套签到的关系写在卡片的说明里，避免用户以为「不开这个就不签到」：
 * 上游 workbuddy2api 自己就在 9/21 点签到，本卡是**面板侧**的独立调度器，
 * 提供可配时刻、可追溯记录。三套同时开不会错（腾讯回 10001 幂等）。
 */
export function AutoCheckinCard({upstreamId}: {upstreamId?: number | null}) {
  const t = useT();
  const {isAdmin} = useAuth();
  const [cfg, setCfg] = useState<AutoCheckinConfig | null>(null);
  const [hours, setHours] = useState('9,21');
  const [minute, setMinute] = useState('5');
  const [busy, setBusy] = useState(false);
  const [running, setRunning] = useState(false);
  const [loadError, setLoadError] = useState(false);

  const load = useCallback(async () => {
    try {
      const r = await autoCheckinApi.get();
      setCfg(r);
      setHours(r.hours.join(','));
      setMinute(String(r.minute));
      setLoadError(false);
    } catch {
      setLoadError(true);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const save = useCallback(async (patch: {enabled?: boolean; hours?: number[]; minute?: number}) => {
    setBusy(true);
    try {
      const r = await autoCheckinApi.save(patch);
      setCfg(r);
      setHours(r.hours.join(','));
      setMinute(String(r.minute));
      notify.ok(t('autoCheckin.saved'));
    } catch (e) {
      notify.err(errText(e));
      await load();
    } finally {
      setBusy(false);
    }
  }, [load, t]);

  const saveHours = useCallback(async () => {
    const parsed = hours
      .split(/[\s,，]+/)
      .map((s) => s.trim())
      .filter(Boolean)
      .map(Number);
    if (!parsed.length || parsed.some((n) => !Number.isInteger(n) || n < 0 || n > 23)) {
      notify.err(t('autoCheckin.hoursInvalid'));
      return;
    }
    await save({hours: Array.from(new Set(parsed)).sort((a, b) => a - b)});
  }, [hours, save, t]);

  const runNow = useCallback(async () => {
    setRunning(true);
    try {
      const r = await autoCheckinApi.run();
      // 后端在已有任务在跑时返回 {ok:false, busy:true}，但 AutoCheckinRun 类型
      // 里没声明 busy（那是「正在跑」的瞬时状态，不属于执行记录）。这里按
      // 结构判断，不强行扩类型。
      const busyNow = (r as {busy?: boolean}).busy === true;
      if (busyNow) notify.info(t('autoCheckin.busy'));
      else if (r.ok) notify.ok(t('autoCheckin.runDone'), r.message);
      else notify.err(r.message || t('autoCheckin.runFailed'));
      await load();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setRunning(false);
    }
  }, [load, t]);

  if (loadError) {
    return (
      <div className="rounded-lg border border-border/60 px-3 py-2 text-xs text-muted-foreground">
        {t('autoCheckin.loadFailed')}
      </div>
    );
  }
  if (!cfg) {
    return (
      <div className="flex items-center gap-2 rounded-lg border border-border/60 px-3 py-2 text-xs text-muted-foreground">
        <Loader2 className="h-3.5 w-3.5 animate-pulse" />
        {t('common.loading')}
      </div>
    );
  }

  const nextRun = cfg.next_run ? fmtDateTime(cfg.next_run) : '—';
  const last = cfg.history.length ? cfg.history[cfg.history.length - 1] : null;

  return (
    <div className="rounded-lg border border-border/60">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-3 py-2">
        <div className="flex items-center gap-2">
          <CalendarCheck className="h-4 w-4 text-muted-foreground" />
          <span className="text-sm font-medium">{t('autoCheckin.title')}</span>
          <Badge variant={cfg.enabled ? 'default' : 'secondary'} className="border-0">
            {cfg.enabled ? t('autoCheckin.on') : t('autoCheckin.off')}
          </Badge>
        </div>
        <div className="flex items-center gap-2">
          <span className="text-[11px] text-muted-foreground">
            {t('autoCheckin.nextRun', {time: nextRun})}
          </span>
          {isAdmin && (
            <Switch
              checked={cfg.enabled}
              disabled={busy}
              aria-label={t('autoCheckin.title')}
              onCheckedChange={(v) => void save({enabled: v})}
            />
          )}
        </div>
      </div>

      <div className="flex flex-wrap items-end gap-3 px-3 py-2">
        <div className="flex flex-col gap-1">
          <label className="text-[11px] text-muted-foreground">{t('autoCheckin.hours')}</label>
          <Input
            className="h-8 w-32"
            value={hours}
            onChange={(e) => setHours(e.target.value)}
            onBlur={() => void saveHours()}
            disabled={!isAdmin || busy}
          />
        </div>
        <div className="flex flex-col gap-1">
          <label className="text-[11px] text-muted-foreground">{t('autoCheckin.minute')}</label>
          <Input
            className="h-8 w-20"
            value={minute}
            onChange={(e) => setMinute(e.target.value)}
            onBlur={() => {
              const n = Number(minute);
              if (Number.isInteger(n) && n >= 0 && n <= 59) void save({minute: n});
              else notify.err(t('autoCheckin.minuteInvalid'));
            }}
            disabled={!isAdmin || busy}
          />
        </div>
        {isAdmin && (
          <Button size="sm" variant="outline" className="rounded-full" onClick={() => void saveHours()} disabled={busy}>
            <Save className="h-3.5 w-3.5" />
            {t('common.save')}
          </Button>
        )}
        {isAdmin && (
          <Button size="sm" variant="outline" className="rounded-full" onClick={runNow} disabled={running}>
            {running ? <Loader2 className="h-3.5 w-3.5 animate-pulse" /> : <Play className="h-3.5 w-3.5" />}
            {t('autoCheckin.runNow')}
          </Button>
        )}
        <span className="text-[11px] text-muted-foreground">
          {last
            ? t('autoCheckin.lastRun', {time: fmtDateTime(last.ts), msg: last.message})
            : t('autoCheckin.never')}
        </span>
      </div>
      <p className="px-3 pb-2 text-[11px] leading-relaxed text-muted-foreground">
        {t('autoCheckin.hint')}
      </p>
    </div>
  );
}
