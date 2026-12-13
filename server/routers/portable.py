"""快速接入 + 账号数据包：创建密钥、给出连接地址、导出/导入**仅账号**的数据包。

## 两个功能，一个模块

1. **快速接入**（`/api/quickstart/*`）
   一条请求建好一把密钥并返回下游该填的 Base URL。省掉「先去密钥页点新建、
   再回来抄地址」这一圈 —— 新用户最容易卡住的正是这两步。

2. **账号数据包**（`/api/portable/*`）
   `GET /api/portable/export` 导出一个 zip，`POST /api/portable/import` 传回来
   就能在另一台机器上一键恢复账号。**包里只有 WorkBuddy 账号本身**：

        manifest.json            格式标识 + 版本 + 导出时间 + 账号数
        accounts/workbuddy-*.json 每个账号的 auth 文件（原样字节）
        notes.json               账号备注 {uid: note}
        additions.json           添加时间 {uid: added_at}

   **不含**：`users.json`（管理员账号与密码哈希）、`manager.db`（审计日志、
   请求日志、密钥表）、`.env`（上游 api_key、会话签名密钥）。这三样都属于
   「这台机器的管理数据」，跟着账号包走到别的机器上等于把别人的后台一起搬过去。
   导入端也**只写入账号目录与两张备注表**，绝不碰 users / keys / audit。

## 安全边界

- 两个接口都要求**管理员**（`require_admin`）；导出尤其敏感：包里有 accessToken，
  所以每次导出都写审计，并声明 `Cache-Control: no-store`。
- 导入只接受本模块自己导出的格式（校验 manifest），不解析任意 zip：
  解压时逐条校验路径必须是 `accounts/<单层文件名>`，防止 zip-slip。
- 导入**默认不覆盖**已有账号（同 uid 的凭证不动），需要覆盖时显式传
  `overwrite=true`。这样「导入一个旧包」不会把正在用的 token 换成过期的。
"""
from __future__ import annotations

import io
import json
import logging
import time
import zipfile
from pathlib import Path

from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, Request, UploadFile
from fastapi.responses import StreamingResponse

from .. import config, db, keysvc, security, upstreamsvc
from ..iputil import client_ip
from ..services import reload, tencent, wb2api

logger = logging.getLogger('workbuddy.portable')

router = APIRouter(prefix='/api', tags=['portable'])

PACKAGE_FORMAT = 'workbuddy-manager/portable-accounts'
PACKAGE_VERSION = 1
_MAX_PACKAGE_BYTES = 8 * 1024 * 1024
_MAX_ACCOUNTS = 500


# ── 分组与目录 ────────────────────────────────────────────────────
def _group(upstream_id: int | None) -> dict:
    """与 accounts._group 同一口径：None / 0 = 默认分组。"""
    if not isinstance(upstream_id, int) or upstream_id == 0:
        return upstreamsvc.default_upstream()
    row = upstreamsvc.get_upstream(upstream_id)
    if row is None:
        raise HTTPException(status_code=404, detail='分组不存在（可能已被删除）')
    return row


def _auth_dir(upstream_id: int | None) -> tuple[dict, Path]:
    group = _group(upstream_id)
    raw = str(group.get('auth_dir') or '').strip()
    if not raw:
        raise HTTPException(
            status_code=409,
            detail=f"分组「{group['name']}」没有配置本地账号目录，无法导入导出账号",
        )
    return group, Path(raw)


# ── 快速接入 ──────────────────────────────────────────────────────
@router.get('/quickstart/endpoint')
def quickstart_endpoint(request: Request,
                        user: dict = Depends(security.current_user)) -> dict:
    """下游客户端该填的地址。

    三种地址分开给，原因见函数体注释：浏览器的 origin 不一定等于下游该连的地址，
    而 Docker / 反代部署下「127.0.0.1」到底指哪台机器也因人而异。
    """
    port = config.PORT
    host = config.HOST
    base_path = config.BASE_PATH
    wildcard = host in ('0.0.0.0', '::', '')
    loopback = '127.0.0.1' if wildcard else host
    local = f'http://{loopback}:{port}{base_path}/v1'
    origin = str(request.headers.get('origin') or '').rstrip('/')
    if not origin:
        proto = str(request.headers.get('x-forwarded-proto') or '').split(',')[0].strip()
        proto = proto or request.url.scheme
        origin = f'{proto}://{request.headers.get("host") or ""}'.rstrip('/')
    external = f'{origin}{base_path}/v1' if origin else ''
    return {
        'base_url': local,
        'base_url_local': local,
        'base_url_external': external,
        'host': host,
        'port': port,
        'wildcard': wildcard,
        'display': f"127.0.0.1:{port}",
        'lan_hint': (f'服务监听在 {host}：局域网里别的机器要把 127.0.0.1 换成本机 IP，'
                     f'例如 http://<本机IP>:{port}{base_path}/v1') if wildcard else '',
        'keys_page': f'{base_path}/keys',
    }


@router.post('/quickstart/key')
def quickstart_create_key(request: Request,
                          body: dict = Body(default_factory=dict),
                          user: dict = Depends(security.require_admin)) -> dict:
    """一键创建一把密钥并返回明文 + 连接地址（用于「快速接入」卡片）。

    只建最小可用的一把：不限额度、不限模型、不限 IP。要更细的约束去密钥页改
    （那把页支持逐项编辑，改的是同一条记录）。
    """
    name = str(body.get('name') or '').strip()[:64]
    if not name:
        name = 'quick-' + time.strftime('%m%d-%H%M')
    try:
        created = keysvc.create_key(name=name, models=[], quota=0, realm='')
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    ip = client_ip(request)
    security.audit(user, 'quickstart.key', str(created.get('name') or ''),
                   f"id={created.get('id')}；来源 {ip}", ip=ip)
    info = quickstart_endpoint(request, user)
    return {
        **info,
        'id': created.get('id'),
        'name': created.get('name'),
        'key': created.get('key') or created.get('token') or '',
        'prefix': created.get('prefix') or '',
        'models_endpoint': f"{info['base_url']}/models",
    }


# ── 账号数据包 ────────────────────────────────────────────────────
def _package_name() -> str:
    return 'workbuddy-accounts-' + time.strftime('%Y%m%d-%H%M%S') + '.zip'


@router.get('/portable/export')
def export_package(
    request: Request,
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.require_session_admin),
) -> StreamingResponse:
    """导出「仅账号」数据包（不含管理员账号、密钥、日志）。

    包里每个账号文件都是**原样字节**：不解析再序列化，才不会因为字段顺序 /
    未知字段丢失而把上游不认识的形态写坏。
    """
    group, auth_dir = _auth_dir(upstream_id)
    base = auth_dir.resolve()
    files = sorted(auth_dir.glob('workbuddy*.json'))
    files += sorted(auth_dir.glob('workbuddy*.json.disabled'))
    notes = db.account_notes()
    additions = db.account_added_times(base)

    payload = io.BytesIO()
    exported: list[dict] = []
    seen: set[str] = set()
    with zipfile.ZipFile(payload, mode='w', compression=zipfile.ZIP_DEFLATED) as zf:
        for path in files:
            try:
                if not path.is_file() or path.resolve().parent != base:
                    continue
                raw = path.read_bytes()
                parsed = json.loads(raw.decode('utf-8'))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                logger.warning('数据包导出跳过无法解析的账号文件 file=%s', path.name)
                continue
            name = path.name
            entry = name[:-len('.disabled')] if name.endswith('.disabled') else name
            if entry in seen:
                continue
            seen.add(entry)
            zf.writestr(f'accounts/{entry}', raw)
            acct = (parsed.get('account') if isinstance(parsed, dict) else None) or {}
            uid = str(acct.get('uid') or '')
            exported.append({
                'file': entry,
                'uid': uid,
                'nickname': str(acct.get('nickname') or ''),
                'disabled': name.endswith('.disabled'),
            })

        zf.writestr('notes.json', json.dumps(notes, ensure_ascii=False, indent=2))
        zf.writestr('additions.json', json.dumps(additions, ensure_ascii=False, indent=2))
        zf.writestr('manifest.json', json.dumps({
            'format': PACKAGE_FORMAT,
            'version': PACKAGE_VERSION,
            'exported_at': int(time.time()),
            'upstream': group.get('name') or '默认上游',
            'account_count': len(exported),
            # 明确写出来，读包的人一眼能确认「这里面没有管理员数据」
            'contains': ['accounts', 'notes', 'additions'],
            'excludes': ['users', 'api_keys', 'audit_logs', 'request_logs', 'env'],
            'accounts': exported,
        }, ensure_ascii=False, indent=2))

    payload.seek(0)
    ip = client_ip(request)
    security.audit(user, 'portable.export', group['name'],
                   f'导出 {len(exported)} 个账号（仅账号数据）；来源 {ip}', ip=ip)
    return StreamingResponse(
        payload,
        media_type='application/zip',
        headers={
            'Content-Disposition': f'attachment; filename="{_package_name()}"',
            # 包里有 accessToken：不许任何中间层缓存
            'Cache-Control': 'no-store, no-cache, must-revalidate, private',
            'Pragma': 'no-cache',
        },
    )


@router.get('/portable/preview')
def preview_package(
    upstream_id: int | None = Query(None),
    user: dict = Depends(security.current_user),
) -> dict:
    """导出前的清单：有多少账号、多少条备注（不生成压缩包）。"""
    group, auth_dir = _auth_dir(upstream_id)
    accounts = wb2api.list_auth_accounts(auth_dir)
    notes = db.account_notes()
    return {
        'group': group['name'],
        'auth_dir': str(auth_dir),
        'account_count': len(accounts),
        'note_count': len(notes),
        'excluded': ['管理员账号（users.json）', '密钥（api_keys）',
                     '审计与请求日志', '.env / 上游 api_key'],
    }


def _safe_member(name: str) -> bool:
    """只允许 `accounts/<单层文件名>`；挡掉 zip-slip 与任意路径。"""
    if not name.startswith('accounts/'):
        return False
    rest = name[len('accounts/'):]
    return bool(rest) and '/' not in rest and '\\' not in rest \
        and '..' not in rest and rest.startswith('workbuddy')


@router.post('/portable/import')
async def import_package(
    request: Request,
    file: UploadFile = File(...),
    upstream_id: int | None = Query(None),
    overwrite: bool = Query(False),
    user: dict = Depends(security.require_session_admin),
) -> dict:
    """导入账号数据包：只写账号目录 + 备注，不碰管理员数据。"""
    raw = await file.read()
    if len(raw) > _MAX_PACKAGE_BYTES:
        raise HTTPException(status_code=413, detail='数据包超过 8 MB，已拒绝')
    try:
        zf = zipfile.ZipFile(io.BytesIO(raw))
    except zipfile.BadZipFile as exc:
        raise HTTPException(status_code=400, detail='不是有效的 zip 数据包') from exc

    names = set(zf.namelist())
    if 'manifest.json' not in names:
        raise HTTPException(
            status_code=400,
            detail='数据包里没有 manifest.json —— 这不是本项目导出的账号数据包',
        )
    try:
        manifest = json.loads(zf.read('manifest.json').decode('utf-8'))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HTTPException(status_code=400, detail='manifest.json 解析失败') from exc
    if str(manifest.get('format') or '') != PACKAGE_FORMAT:
        raise HTTPException(
            status_code=400,
            detail=f"数据包格式不符（期望 {PACKAGE_FORMAT}，实际 "
                   f"{manifest.get('format')!r}）",
        )

    group, auth_dir = _auth_dir(upstream_id)
    auth_dir.mkdir(parents=True, exist_ok=True)

    added: list[dict] = []
    overwritten: list[dict] = []
    skipped: list[dict] = []
    failed: list[dict] = []

    entries = [n for n in sorted(names) if _safe_member(n)]
    if len(entries) > _MAX_ACCOUNTS:
        raise HTTPException(status_code=400, detail=f'账号数超过 {_MAX_ACCOUNTS}，已拒绝')

    for name in entries:
        file_name = name[len('accounts/'):]
        try:
            parsed = json.loads(zf.read(name).decode('utf-8'))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            failed.append({'file': file_name, 'reason': f'JSON 解析失败：{exc}'})
            continue
        account = parsed.get('account') if isinstance(parsed, dict) else None
        auth = parsed.get('auth') if isinstance(parsed, dict) else None
        if not isinstance(account, dict) or not isinstance(auth, dict):
            failed.append({'file': file_name, 'reason': '缺少 account / auth 结构'})
            continue
        uid = str(account.get('uid') or '')
        if not uid:
            failed.append({'file': file_name, 'reason': '缺少 uid'})
            continue
        access = str(auth.get('accessToken') or '')
        if not access:
            failed.append({'file': file_name, 'reason': '缺少 accessToken'})
            continue
        payload = {
            'uid': uid,
            'access_token': access,
            'refresh_token': str(auth.get('refreshToken') or ''),
            'expires_at': int(auth.get('expiresAt') or 0),
            'domain': str(auth.get('domain') or ''),
            'realm': str(auth.get('realm') or ''),
            'enterprise_id': str(account.get('enterpriseId') or ''),
            'nickname': str(account.get('nickname') or ''),
            'device_token': str(parsed.get('device_token') or ''),
            'proxy': str(parsed.get('proxy') or ''),
        }
        try:
            written, existed = tencent.write_auth_file(
                payload, auth_dir, allow_overwrite=True) if overwrite else \
                tencent.write_auth_file(payload, auth_dir, allow_overwrite=False)
        except tencent.AccountExistsError:
            skipped.append({'file': file_name, 'uid': uid, 'reason': '账号已存在（未覆盖）'})
            continue
        except (ValueError, OSError) as exc:
            failed.append({'file': file_name, 'uid': uid, 'reason': str(exc)})
            continue
        item = {'file': written, 'uid': uid, 'nickname': payload['nickname']}
        (overwritten if existed else added).append(item)

    # 备注与添加时间：只补不改（已有备注以本机为准）
    notes_applied = 0
    if 'notes.json' in names:
        try:
            notes = json.loads(zf.read('notes.json').decode('utf-8'))
            existing = db.account_notes()
            for uid, note in (notes or {}).items():
                if not isinstance(uid, str) or not isinstance(note, str):
                    continue
                if uid in existing:
                    continue
                db.set_account_note(uid, note)
                notes_applied += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning('数据包备注导入失败（不影响账号）：%s', exc)

    scope = str(auth_dir.resolve())
    additions_applied = 0
    if 'additions.json' in names:
        try:
            additions = json.loads(zf.read('additions.json').decode('utf-8'))
            if isinstance(additions, dict):
                for uid, ts in additions.items():
                    if isinstance(uid, str) and isinstance(ts, (int, float)):
                        db.record_account_added_at(uid, scope, float(ts))
                        additions_applied += 1
        except Exception as exc:  # noqa: BLE001
            logger.warning('数据包添加时间导入失败（不影响账号）：%s', exc)

    if added or overwritten:
        reload.request_reload_or_restart(
            (added + overwritten)[0]['uid'], upstream=_reload_target(group))
    ip = client_ip(request)
    security.audit(user, 'portable.import', group['name'],
                   f"新增 {len(added)} / 覆盖 {len(overwritten)} / 跳过 {len(skipped)} / "
                   f"失败 {len(failed)}；来源 {ip}", ip=ip)
    return {
        'ok': True,
        'group': group['name'],
        'added': added,
        'overwritten': overwritten,
        'skipped': skipped,
        'failed': failed,
        'notes_applied': notes_applied,
        'additions_applied': additions_applied,
        'total_in_package': len(entries),
    }


def _reload_target(group: dict) -> dict | None:
    return None if group.get('is_default') else group
