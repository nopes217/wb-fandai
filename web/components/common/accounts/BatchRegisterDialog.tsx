'use client';

import {useCallback, useEffect, useRef, useState} from 'react';
import {Loader2, RefreshCw, Smartphone, UserPlus} from 'lucide-react';

import {errText, registerApi} from '@/lib/api';
import type {RegisterJob} from '@/lib/types';
import {notify} from '@/lib/toast';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Input} from '@/components/ui/input';
import {Badge} from '@/components/ui/badge';
import {
  Dialog,
  DialogBody,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/animate-ui/radix/dialog';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';

/**
 * 批量注册对话框。
 *
 * 两条路都走同一套后端协议（auth-v2 signin 手机号流程）：
 *
 *  1. **批量**：一行一个手机号 + 一个「取码地址」。后端对每个号建独立会话、
 *     并发发码，然后轮询取码地址拿验证码，验证通过后自动换 token 并写进
 *     账号池。进度轮询 `/api/register/jobs`，每 2 秒一次。
 *  2. **单条**：输入手机号 → 发码 → 人工填验证码 → 提交。适合只加一两个号，
 *     或者接码平台还没接好时先试通链路。
 *
 * 为什么状态里要区分 `captcha`：腾讯对连续发码会要人机验证，这时**不是代码错**，
 * 而是需要过一次验证码或换出口 IP。把它单独标出来，用户才知道该做什么。
 */
export function BatchRegisterDialog({
  open,
  onOpenChange,
  upstreamId,
  onSuccess,
}: {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  upstreamId?: number | null;
  onSuccess?: () => void;
}) {
  const t = useT();
  const [mode, setMode] = useState<'batch' | 'single'>('batch');
  const [phones, setPhones] = useState('');
  const [codeUrl, setCodeUrl] = useState('');
  const [concurrency, setConcurrency] = useState('2');
  const [realm, setRealm] = useState<'cn' | 'global'>('cn');
  const [busy, setBusy] = useState(false);
  const [jobs, setJobs] = useState<RegisterJob[]>([]);
  const [stats, setStats] = useState<Record<string, number>>({});
  const pollRef = useRef<ReturnType<typeof setInterval> | null>(null);

  // 单条模式
  const [singlePhone, setSinglePhone] = useState('');
  const [sessionId, setSessionId] = useState('');
  const [smsCode, setSmsCode] = useState('');
  const [singleBusy, setSingleBusy] = useState(false);

  const stopPoll = useCallback(() => {
    if (pollRef.current) {
      clearInterval(pollRef.current);
      pollRef.current = null;
    }
  }, []);

  const loadJobs = useCallback(async () => {
    try {
      const r = await registerApi.jobs();
      setJobs(r.jobs);
      setStats(r.stats);
      // 全部结束（没有 queued / running）就停轮询，别让页面一直空转
      const active = r.jobs.some((j) => j.status === 'queued' || j.status === 'running');
      if (!active) stopPoll();
    } catch {
      /* 轮询失败不打断界面，下一轮再试 */
    }
  }, [stopPoll]);

  useEffect(() => {
    if (!open) {
      stopPoll();
      return;
    }
    void loadJobs();
    pollRef.current = setInterval(() => void loadJobs(), 2000);
    return stopPoll;
  }, [open, loadJobs, stopPoll]);

  const submitBatch = useCallback(async () => {
    const list = phones
      .split(/[\s,;，；]+/)
      .map((s) => s.trim())
      .filter(Boolean);
    if (!list.length) {
      notify.err(t('batchRegister.needPhones'));
      return;
    }
    if (!codeUrl.trim()) {
      notify.err(t('batchRegister.needCodeUrl'));
      return;
    }
    setBusy(true);
    try {
      const r = await registerApi.batch(
        {
          phones: list,
          realm,
          concurrency: Number(concurrency) || 2,
          code_source: {type: 'http', url: codeUrl.trim(), timeout: 180},
        },
        upstreamId,
      );
      notify.ok(t('batchRegister.submitted'), t('batchRegister.submittedDetail', {n: r.count}));
      await loadJobs();
      if (!pollRef.current) {
        pollRef.current = setInterval(() => void loadJobs(), 2000);
      }
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  }, [phones, codeUrl, concurrency, realm, upstreamId, loadJobs, t]);

  const startSingle = useCallback(async () => {
    if (!singlePhone.trim()) {
      notify.err(t('batchRegister.needOnePhone'));
      return;
    }
    setSingleBusy(true);
    try {
      const r = await registerApi.startSession(singlePhone.trim(), realm);
      setSessionId(r.session_id);
      notify.ok(t('batchRegister.smsSent'), r.phone);
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSingleBusy(false);
    }
  }, [singlePhone, realm, t]);

  const verifySingle = useCallback(async () => {
    if (!sessionId) {
      notify.err(t('batchRegister.needSession'));
      return;
    }
    if (!smsCode.trim()) {
      notify.err(t('batchRegister.needSmsCode'));
      return;
    }
    setSingleBusy(true);
    try {
      const r = await registerApi.verify(sessionId, smsCode.trim(), upstreamId);
      if (r.ok) {
        notify.ok(t('batchRegister.success'), r.uid || '');
        setSessionId('');
        setSmsCode('');
        setSinglePhone('');
        onSuccess?.();
        await loadJobs();
      } else {
        notify.err(r.message || r.status || '');
      }
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setSingleBusy(false);
    }
  }, [sessionId, smsCode, upstreamId, onSuccess, loadJobs, t]);

  const statusTone = (s: string) =>
    s === 'success'
      ? 'bg-emerald-600 text-white'
      : s === 'failed'
        ? 'bg-red-600 text-white'
        : s === 'captcha'
          ? 'bg-amber-500 text-white'
          : s === 'running'
            ? 'bg-blue-600 text-white'
            : 'bg-muted text-muted-foreground';

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-2xl">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <UserPlus className="h-4 w-4" />
            {t('batchRegister.title')}
          </DialogTitle>
          <DialogDescription>{t('batchRegister.desc')}</DialogDescription>
        </DialogHeader>

        <DialogBody className="space-y-4">
          <div className="flex gap-2">
            <Button
              size="sm"
              variant={mode === 'batch' ? 'default' : 'outline'}
              className="rounded-full"
              onClick={() => setMode('batch')}
            >
              {t('batchRegister.tabBatch')}
            </Button>
            <Button
              size="sm"
              variant={mode === 'single' ? 'default' : 'outline'}
              className="rounded-full"
              onClick={() => setMode('single')}
            >
              {t('batchRegister.tabSingle')}
            </Button>
          </div>

          {mode === 'batch' ? (
            <div className="space-y-3">
              <label className="block text-xs font-medium text-muted-foreground">
                {t('batchRegister.phonesLabel')}
              </label>
              <textarea
                className="min-h-[6.5rem] w-full rounded-md border border-input bg-background px-3 py-2 text-sm shadow-xs outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50"
                placeholder={t('batchRegister.phonesPlaceholder')}
                value={phones}
                onChange={(e) => setPhones(e.target.value)}
              />
              <label className="block text-xs font-medium text-muted-foreground">
                {t('batchRegister.codeUrlLabel')}
              </label>
              <Input
                placeholder="http://127.0.0.1:8080/sms?phone={phone}"
                value={codeUrl}
                onChange={(e) => setCodeUrl(e.target.value)}
              />
              <p className="text-[11px] leading-relaxed text-muted-foreground">
                {t('batchRegister.codeUrlHint')}
              </p>
              <div className="flex flex-wrap items-center gap-3">
                <div className="flex items-center gap-2">
                  <span className="text-xs text-muted-foreground">
                    {t('batchRegister.concurrency')}
                  </span>
                  <Select value={concurrency} onValueChange={setConcurrency}>
                    <SelectTrigger className="h-8 w-20" aria-label={t('batchRegister.concurrency')}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      {['1', '2', '3', '5'].map((v) => (
                        <SelectItem key={v} value={v}>
                          {v}
                        </SelectItem>
                      ))}
                    </SelectContent>
                  </Select>
                </div>
                <div className="flex items-center gap-2">
                  <span className="text-xs text-muted-foreground">
                    {t('batchRegister.realm')}
                  </span>
                  <Select value={realm} onValueChange={(v) => setRealm(v as 'cn' | 'global')}>
                    <SelectTrigger className="h-8 w-28" aria-label={t('batchRegister.realm')}>
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="cn">{t('realm.cn')}</SelectItem>
                      <SelectItem value="global">{t('realm.global')}</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
              </div>
            </div>
          ) : (
            <div className="space-y-3">
              <div className="flex gap-2">
                <Input
                  placeholder={t('batchRegister.phonePlaceholder')}
                  value={singlePhone}
                  onChange={(e) => setSinglePhone(e.target.value)}
                />
                <Button
                  size="sm"
                  variant="outline"
                  className="shrink-0 rounded-full"
                  onClick={startSingle}
                  disabled={singleBusy}
                >
                  {singleBusy ? <Loader2 className="h-3.5 w-3.5 animate-pulse" /> : <Smartphone className="h-3.5 w-3.5" />}
                  {t('batchRegister.sendSms')}
                </Button>
              </div>
              <div className="flex gap-2">
                <Input
                  placeholder={t('batchRegister.smsCodePlaceholder')}
                  value={smsCode}
                  onChange={(e) => setSmsCode(e.target.value)}
                  disabled={!sessionId}
                />
                <Button
                  size="sm"
                  className="shrink-0 rounded-full"
                  onClick={verifySingle}
                  disabled={!sessionId || singleBusy}
                >
                  {singleBusy ? <Loader2 className="h-3.5 w-3.5 animate-pulse" /> : null}
                  {t('batchRegister.verify')}
                </Button>
              </div>
              <p className="text-[11px] text-muted-foreground">
                {t('batchRegister.singleHint')}
              </p>
            </div>
          )}

          {jobs.length > 0 && (
            <div className="rounded-md border border-border/60">
              <div className="flex items-center justify-between border-b border-border/60 px-3 py-2">
                <span className="text-xs font-medium">{t('batchRegister.jobsTitle')}</span>
                <div className="flex items-center gap-2">
                  <span className="text-[11px] text-muted-foreground">
                    {t('batchRegister.statsLine', {
                      total: stats.total ?? 0,
                      ok: stats.success ?? 0,
                      fail: (stats.failed ?? 0) + (stats.captcha ?? 0),
                    })}
                  </span>
                  <Button size="sm" variant="ghost" className="h-6 px-2" onClick={() => void loadJobs()}>
                    <RefreshCw className="h-3 w-3" />
                  </Button>
                </div>
              </div>
              <div className="max-h-56 overflow-auto">
                <table className="w-full text-xs">
                  <tbody>
                    {jobs.map((j) => (
                      <tr key={j.id} className="border-b border-border/40 last:border-0">
                        <td className="whitespace-nowrap px-3 py-1.5 tabular-nums">{j.phone}</td>
                        <td className="px-2 py-1.5">
                          <Badge className={`${statusTone(j.status)} border-0`}>
                            {t(`batchRegister.status.${j.status}`) === `batchRegister.status.${j.status}`
                              ? j.status
                              : t(`batchRegister.status.${j.status}`)}
                          </Badge>
                        </td>
                        <td className="px-3 py-1.5 text-muted-foreground">{j.message}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            </div>
          )}
        </DialogBody>

        <DialogFooter>
          <Button variant="outline" className="rounded-full" onClick={() => onOpenChange(false)}>
            {t('common.close')}
          </Button>
          {mode === 'batch' && (
            <Button className="rounded-full" onClick={submitBatch} disabled={busy}>
              {busy ? <Loader2 className="h-3.5 w-3.5 animate-pulse" /> : null}
              {t('batchRegister.submit')}
            </Button>
          )}
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
