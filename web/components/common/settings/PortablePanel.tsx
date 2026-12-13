'use client';

import {useCallback, useEffect, useRef, useState} from 'react';
import {Download, Loader2, PackageOpen, Upload} from 'lucide-react';

import {errText, portableApi} from '@/lib/api';
import type {PortablePreview} from '@/lib/types';
import {notify} from '@/lib/toast';
import {useAuth} from '@/lib/auth-context';
import {useT} from '@/lib/i18n/provider';
import {Button} from '@/components/ui/button';
import {Badge} from '@/components/ui/badge';
import {Switch} from '@/components/ui/switch';

/**
 * 账号数据包面板（设置 → 数据备份）。
 *
 * 与「PostgreSQL 异地备份」的分工：那个是**整库**备份（含密钥、日志、审计），
 * 用于灾难恢复；这个是**只搬账号**的数据包，用于换机 / 分享给同事 / 存档，
 * 包里不含管理员账号与密钥——导到别人机器上不会把对方后台一起覆盖。
 */
export function PortablePanel({upstreamId}: {upstreamId?: number | null}) {
  const t = useT();
  const {isAdmin} = useAuth();
  const [preview, setPreview] = useState<PortablePreview | null>(null);
  const [busy, setBusy] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [overwrite, setOverwrite] = useState(false);
  const [result, setResult] = useState<Record<string, unknown> | null>(null);
  const fileRef = useRef<HTMLInputElement>(null);

  const load = useCallback(async () => {
    try {
      setPreview(await portableApi.preview(upstreamId));
    } catch {
      setPreview(null);
    }
  }, [upstreamId]);

  useEffect(() => {
    void load();
  }, [load]);

  const doExport = useCallback(async () => {
    setBusy(true);
    try {
      const blob = await portableApi.exportPackage(upstreamId);
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = `workbuddy-accounts-${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '')}.zip`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      notify.ok(t('portable.exportDone'));
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setBusy(false);
    }
  }, [upstreamId, t]);

  const doImport = useCallback(async (file: File) => {
    setUploading(true);
    setResult(null);
    try {
      const r = await portableApi.importPackage(file, upstreamId, overwrite);
      setResult(r as unknown as Record<string, unknown>);
      notify.ok(
        t('portable.importDone'),
        t('portable.importDetail', {
          added: (r.added || []).length,
          overwritten: (r.overwritten || []).length,
          skipped: (r.skipped || []).length,
          failed: (r.failed || []).length,
        }),
      );
      await load();
    } catch (e) {
      notify.err(errText(e));
    } finally {
      setUploading(false);
      if (fileRef.current) fileRef.current.value = '';
    }
  }, [upstreamId, overwrite, load, t]);

  const added = Array.isArray(result?.added) ? (result!.added as unknown[]) : [];
  const failed = Array.isArray(result?.failed) ? (result!.failed as unknown[]) : [];
  const skipped = Array.isArray(result?.skipped) ? (result!.skipped as unknown[]) : [];

  return (
    <section className="rounded-2xl border border-border/60">
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-border/60 px-4 py-2.5">
        <div className="flex items-center gap-2">
          <PackageOpen className="h-4 w-4 text-muted-foreground" />
          <span className="text-sm font-medium">{t('portable.title')}</span>
          {preview && (
            <Badge variant="secondary" className="border-0 text-[10px]">
              {t('portable.accountCount', {n: preview.account_count})}
            </Badge>
          )}
        </div>
        <div className="flex items-center gap-2">
          <Button size="sm" variant="outline" className="rounded-full" onClick={doExport} disabled={busy}>
            {busy ? <Loader2 className="h-3.5 w-3.5 animate-pulse" /> : <Download className="h-3.5 w-3.5" />}
            {t('portable.export')}
          </Button>
          {isAdmin && (
            <>
              <Button
                size="sm"
                className="rounded-full"
                onClick={() => fileRef.current?.click()}
                disabled={uploading}
              >
                {uploading ? <Loader2 className="h-3.5 w-3.5 animate-pulse" /> : <Upload className="h-3.5 w-3.5" />}
                {t('portable.import')}
              </Button>
              <input
                ref={fileRef}
                type="file"
                accept=".zip,application/zip"
                className="hidden"
                onChange={(e) => {
                  const f = e.target.files?.[0];
                  if (f) void doImport(f);
                }}
              />
            </>
          )}
        </div>
      </div>

      <div className="space-y-2 px-4 py-3">
        <p className="text-[11px] leading-relaxed text-muted-foreground">
          {t('portable.desc')}
        </p>
        {isAdmin && (
          <div className="flex items-center gap-2">
            <Switch
              checked={overwrite}
              onCheckedChange={setOverwrite}
              aria-label={t('portable.overwrite')}
            />
            <span className="text-[11px] text-muted-foreground">{t('portable.overwrite')}</span>
          </div>
        )}
        {preview && (
          <div className="flex flex-wrap gap-x-3 gap-y-1 text-[11px] text-muted-foreground">
            <span>{t('portable.group', {name: preview.group})}</span>
            <span>{t('portable.noteCount', {n: preview.note_count})}</span>
          </div>
        )}
        {preview && (
          <p className="text-[11px] leading-relaxed text-muted-foreground">
            {t('portable.excludes', {list: preview.excluded.join('、')})}
          </p>
        )}
        {result && (
          <div className="rounded-md border border-border/60 px-3 py-2 text-[11px]">
            <div className="flex flex-wrap gap-x-3 gap-y-1">
              <span className="text-emerald-600 dark:text-emerald-400">
                {t('portable.added', {n: added.length})}
              </span>
              <span>{t('portable.skippedN', {n: skipped.length})}</span>
              <span className={failed.length ? 'text-red-600 dark:text-red-400' : ''}>
                {t('portable.failedN', {n: failed.length})}
              </span>
            </div>
            {failed.length > 0 && (
              <ul className="mt-1 space-y-0.5 text-muted-foreground">
                {failed.slice(0, 5).map((f, i) => (
                  <li key={i} className="truncate">
                    {String((f as {file?: string}).file || '')}：
                    {String((f as {reason?: string}).reason || '')}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </div>
    </section>
  );
}
