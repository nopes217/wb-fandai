'use client';

import {useCallback, useEffect, useState} from 'react';
import {KeyRound, Loader2, Plug, RefreshCw, Server} from 'lucide-react';

import {errText, portableApi} from '@/lib/api';
import type {QuickstartEndpoint} from '@/lib/types';
import {notify} from '@/lib/toast';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {CopyButton} from '@/components/ui/copy-button';

interface IssuedKey {
  key: string;
  name: string;
  prefix: string;
}

/**
 * 快速接入卡（密钥页顶部）。
 *
 * 一句话说清「客户端该连哪、用哪把钥匙」：点一下直接建好密钥并把 Base URL
 * 摆在旁边，两者都能一键复制。密钥明文只在这一次返回里存在（面板只存哈希 +
 * 一份明文备份，刷新后列表只显示前缀），所以卡片要求用户当场复制。
 */
export function QuickstartCard() {
  const t = useT();
  const {isAdmin} = useAuth();
  const [info, setInfo] = useState<QuickstartEndpoint | null>(null);
  const [issued, setIssued] = useState<IssuedKey | null>(null);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);

  const load = useCallback(async () => {
    try {
      setInfo(await portableApi.endpoint());
      setFailed(false);
    } catch {
      setFailed(true);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const issue = useCallback(async () => {
    setBusy(true);
    try {
      const r = await portableApi.quickKey();
      setIssued({key: r.key, name: r.name, prefix: r.prefix});
      setInfo(r);
      notify.ok(t('quickstart.created'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  }, [t]);

  if (failed) {
    return (
      <div className="rounded-2xl border border-border/60 px-4 py-3 text-xs text-muted-foreground">
        {t('quickstart.loadFailed')}
      </div>
    );
  }

  return (
    <section className="rounded-2xl border border-border/60 bg-muted/30">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-4 py-2.5">
        <div className="flex items-center gap-2">
          <Plug className="h-4 w-4 text-muted-foreground" />
          <span className="text-sm font-medium">{t('quickstart.title')}</span>
          {info && (
            <Badge variant="secondary" className="border-0 font-mono text-[10px]">
              <Server className="mr-1 h-3 w-3" />
              {info.display}
            </Badge>
          )}
        </div>
        {isAdmin && (
          <Button size="sm" className="rounded-full" onClick={issue} disabled={busy}>
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-pulse" /> : <KeyRound className="h-3.5 w-3.5" />}
            {t('quickstart.create')}
          </Button>
        )}
      </div>

      <div className="space-y-2 px-4 py-3">
        <div className="flex flex-wrap items-center gap-2">
          <span className="w-20 shrink-0 text-[11px] text-muted-foreground">Base URL</span>
          <code className="min-w-0 flex-1 break-all rounded-md bg-background px-2 py-1 font-mono text-[11px]">
            {info?.base_url ?? '—'}
          </code>
          {info?.base_url && <CopyButton value={info.base_url} size="sm" />}
          <Button size="sm" variant="ghost" className="h-7 px-2" onClick={() => void load()}>
            <RefreshCw className="h-3 w-3" />
          </Button>
        </div>

        {info?.base_url_external && info.base_url_external !== info.base_url && (
          <div className="flex flex-wrap items-center gap-2">
            <span className="w-20 shrink-0 text-[11px] text-muted-foreground">
              {t('quickstart.external')}
            </span>
            <code className="min-w-0 flex-1 break-all rounded-md bg-background px-2 py-1 font-mono text-[11px]">
              {info.base_url_external}
            </code>
            <CopyButton value={info.base_url_external} size="sm" />
          </div>
        )}

        {issued && (
          <div className="flex flex-wrap items-center gap-2">
            <span className="w-20 shrink-0 text-[11px] text-muted-foreground">
              {t('quickstart.apiKey')}
            </span>
            <code className="min-w-0 flex-1 break-all rounded-md bg-background px-2 py-1 font-mono text-[11px]">
              {issued.key}
            </code>
            <CopyButton value={issued.key} size="sm" showLabel label={t('common.copy')} />
          </div>
        )}

        {info?.lan_hint && (
          <p className="text-[11px] leading-relaxed text-amber-600 dark:text-amber-400">
            {info.lan_hint}
          </p>
        )}
        <p className="text-[11px] leading-relaxed text-muted-foreground">
          {issued ? t('quickstart.hintCreated') : t('quickstart.hint')}
        </p>
      </div>
    </section>
  );
}
