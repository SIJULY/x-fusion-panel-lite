import asyncio
import json
from urllib.parse import urlparse

from nicegui import app, ui


def _data_theme():
    is_dark = bool(app.storage.user.get('is_dark', True))
    return {
        'is_dark': is_dark,
        'card': 'w-full max-w-2xl p-0 gap-0 flex flex-col overflow-hidden rounded-sm bg-[#070b14] border border-[#1e3a5f]/55 shadow-[0_18px_48px_rgba(0,0,0,0.78)]' if is_dark else 'w-full max-w-2xl p-0 gap-0 flex flex-col overflow-hidden rounded-sm bg-white border border-slate-300/90 shadow-[0_10px_28px_rgba(148,163,184,0.18)]',
        'big_card': 'w-full max-w-2xl max-h-[90vh] flex flex-col gap-0 p-0 overflow-hidden rounded-sm bg-[#070b14] border border-[#1e3a5f]/55 shadow-[0_18px_48px_rgba(0,0,0,0.78)]' if is_dark else 'w-full max-w-2xl max-h-[90vh] flex flex-col gap-0 p-0 overflow-hidden rounded-sm bg-white border border-slate-300/90 shadow-[0_10px_28px_rgba(148,163,184,0.18)]',
        'header': 'justify-between items-center w-full px-5 py-4 border-b border-[#1e3a5f]/60 bg-gradient-to-r from-[#0a1526] to-[#050a14]' if is_dark else 'justify-between items-center w-full px-5 py-4 border-b border-slate-300/90 bg-gradient-to-r from-[#f8fbff] to-[#eaf2ff]',
        'body': 'w-full mt-2 p-5 bg-[#030712]' if is_dark else 'w-full mt-2 p-5 bg-[#f8fbff]',
        'tabs': 'w-full bg-gradient-to-r from-[#0a1526] to-[#050a14] flex-shrink-0 border-b border-[#1e3a5f]/60 text-slate-400' if is_dark else 'w-full bg-gradient-to-r from-[#f8fbff] to-[#eaf2ff] flex-shrink-0 border-b border-slate-300/90 text-slate-500',
        'panels': 'w-full p-6 overflow-y-auto flex-grow bg-[#030712] text-slate-200' if is_dark else 'w-full p-6 overflow-y-auto flex-grow bg-[#f8fbff] text-slate-700',
        'title': 'text-xl font-black text-slate-100 tracking-wide' if is_dark else 'text-xl font-black text-slate-800 tracking-wide',
        'sub': 'text-xs text-slate-500 mb-2',
        'accent': 'text-sm font-black text-cyan-300' if is_dark else 'text-sm font-black text-sky-700',
        'input': 'outlined dark color=cyan standout bg-color="[#050b14]"' if is_dark else 'outlined color=blue',
        'input_dense': 'dense outlined dark color=cyan standout bg-color="[#050b14]"' if is_dark else 'dense outlined color=blue',
        'textarea': 'outlined rows=10 dark color=cyan standout bg-color="[#050b14]"' if is_dark else 'outlined rows=10 color=blue',
        'footer': 'w-full p-4 border-t border-[#1e3a5f]/60 bg-gradient-to-r from-[#0a1526] to-[#050a14]' if is_dark else 'w-full p-4 border-t border-slate-300/90 bg-gradient-to-r from-[#f8fbff] to-[#eaf2ff]',
        'primary': 'w-full bg-cyan-950/45 text-cyan-300 border border-cyan-500/45 hover:bg-cyan-900/55 shadow-[0_0_12px_rgba(34,211,238,0.22)] h-12 font-black rounded-sm' if is_dark else 'w-full bg-sky-100 text-sky-700 border border-sky-300 hover:bg-sky-200 shadow-[0_6px_16px_rgba(56,189,248,0.16)] h-12 font-black rounded-sm',
        'action': 'w-full bg-cyan-950/45 text-cyan-300 border border-cyan-500/45 hover:bg-cyan-900/55 font-black rounded-sm' if is_dark else 'w-full bg-sky-100 text-sky-700 border border-sky-300 hover:bg-sky-200 font-black rounded-sm',
        'panel_box': 'w-full border border-[#1e3a5f]/45 rounded-sm bg-[#0a1120]' if is_dark else 'w-full border border-slate-300/90 rounded-sm bg-white',
        'selector_bar': 'w-full justify-between items-center bg-[#050b14] p-2 rounded-sm border border-[#1e3a5f]/45' if is_dark else 'w-full justify-between items-center bg-sky-50 p-2 rounded-sm border border-slate-300/90',
    }

from app.core.logging import logger
from app.core.state import ADMIN_CONFIG, NODES_DATA, SERVERS_CACHE, SUBS_CACHE
from app.services.probe import install_probe_on_server
from app.services.server_ops import fast_resolve_single_server, normalize_all_server_host_fields
from app.storage.repositories import (
    load_global_key,
    save_admin_config,
    save_global_key,
    save_servers,
    save_subs,
)
from app.ui.common.notifications import safe_copy_to_clipboard, safe_notify

# 本版本实际会读取的 admin_config 键（与全项目里的 ADMIN_CONFIG.get / [] 一一对应）。
# 完整版的备份里会带着精简过程中删掉的功能留下的键——github_* 云备份与 OAuth、
# probe_custom_groups 探针分组、sync_job_* 与 last_sync_time 同步进度等——恢复时
# 按这份白名单过滤，免得 admin_config.json 里堆满谁也不认的字段。
# 用白名单而不是黑名单：这样以后不管还删掉什么功能，旧备份里的残留键都自动被挡掉。
# 新增设置项时记得同步加进来，否则该项无法通过备份恢复。
_LIVE_CONFIG_KEYS = {
    'admin_username', 'admin_password', 'mfa_secret', 'setup_completed', 'session_version',
    'manager_base_url', 'probe_enabled', 'probe_token', 'probe_push_interval', 'auto_follow_ip',
    'pref_ssh_user', 'pref_ssh_port', 'quick_commands',
    'custom_groups', 'group_order',
    'tg_bot_token', 'tg_chat_id',
    'cf_email', 'cf_api_token', 'cf_root_domain',
}

# 这三个键标识「本面板自己」，跨面板导入时必须保留本地值，否则两台面板会串台：
#   manager_base_url —— 探针上报数据的目标地址。装探针时会烧进 VPS 上的
#       /root/x_fusion_agent_lite.py，导入旧面板的地址会让本面板新装的探针继续报给旧面板。
#   probe_token      —— 本面板校验探针推送用的密钥，首次启动时随机生成，两台面板必然不同。
#   session_version  —— 用来作废旧登录态，导入别的面板的值会影响当前会话。
_PANEL_IDENTITY_KEYS = {'manager_base_url', 'probe_token', 'session_version'}


async def open_global_settings_dialog():
    theme = _data_theme()
    with ui.dialog() as d, ui.card().classes(theme['card']):
        with ui.row().classes(theme['header']):
            ui.label('全局 SSH 密钥设置').classes(theme['title'])
            ui.button(icon='close', on_click=d.close).props('flat round dense color=grey').classes('text-slate-400 hover:text-cyan-300 hover:bg-cyan-950/30' if theme['is_dark'] else 'text-slate-500 hover:text-sky-700 hover:bg-sky-100')

        with ui.column().classes(theme['body']):
            ui.label('全局 SSH 私钥').classes(theme['accent'])
            ui.label('当服务器未单独配置密钥时，默认使用此密钥连接。').classes(theme['sub'])
            key_input = ui.textarea(placeholder='-----BEGIN OPENSSH PRIVATE KEY-----', value=await load_global_key()).classes('w-full font-mono text-xs').props(theme['textarea'])

        async def save_all():
            await save_global_key(key_input.value)
            safe_notify('✅ 全局密钥已保存', 'positive')
            d.close()

        with ui.row().classes(theme['footer']):
            ui.button('保存密钥', icon='save', on_click=save_all).props('flat').classes(theme['primary'])
    d.open()


async def open_data_mgmt_dialog():
    theme = _data_theme()

    # 导出前先把主机字段归位，保证备份里的 ssh_host 是 IP、域名落在 cf_primary_domain
    prep = ui.notification('正在校正服务器域名 / IP 字段...', timeout=None, spinner=True)
    try:
        fixed = await normalize_all_server_host_fields(budget=8.0)
        if fixed:
            await save_servers()
            safe_notify(f"已把 {fixed} 台服务器的域名/IP 字段归位", 'positive')
            from app.ui.components.sidebar import render_sidebar_content

            render_sidebar_content.refresh()
    except Exception as e:
        safe_notify(f"主机字段归位失败: {e}", 'warning')
    finally:
        try:
            prep.dismiss()
        except Exception:
            pass

    header_text_cls = 'text-slate-300' if theme['is_dark'] else 'text-slate-700'
    with ui.dialog() as d, ui.card().classes(theme['big_card']):
        with ui.row().classes(theme['header']):
            ui.label('数据备份 / 恢复').classes(theme['title'])
            ui.button(icon='close', on_click=d.close).props('flat round dense color=grey').classes('text-slate-400 hover:text-cyan-300 hover:bg-cyan-950/30' if theme['is_dark'] else 'text-slate-500 hover:text-sky-700 hover:bg-sky-100')

        with ui.tabs().classes(theme['tabs']) \
            .props('indicator-color=cyan active-color=cyan') as tabs:
            tab_export = ui.tab('完整备份 (导出)')
            tab_import = ui.tab('恢复 / 批量添加')

        with ui.tab_panels(tabs, value=tab_import).classes(theme['panels']):
            with ui.tab_panel(tab_export).classes('flex flex-col gap-8 items-center justify-center h-full'):
                full_backup = {
                    "version": "3.0", "timestamp": __import__('time').time(),
                    "servers": SERVERS_CACHE, "subscriptions": SUBS_CACHE,
                    "admin_config": ADMIN_CONFIG, "global_ssh_key": await load_global_key(), "cache": NODES_DATA
                }
                json_str = json.dumps(full_backup, indent=2, ensure_ascii=False)

                with ui.column().classes('items-center gap-2'):
                    ui.icon('cloud_download', size='5rem').classes('opacity-90 text-cyan-400 drop-shadow-[0_0_10px_rgba(34,211,238,0.5)]')
                    ui.label('备份数据已准备就绪').classes('text-xl font-black text-slate-200 tracking-wide' if theme['is_dark'] else 'text-xl font-black text-slate-800 tracking-wide')
                    ui.label(f'包含 {len(SERVERS_CACHE)} 个服务器配置').classes('text-xs text-cyan-500/70')

                with ui.column().classes('w-full max-w-md gap-4'):
                    ui.button('复制到剪贴板', icon='content_copy', on_click=lambda: safe_copy_to_clipboard(json_str)).props('flat').classes('w-full h-12 text-base font-black bg-cyan-950/45 text-cyan-300 border border-cyan-500/45 hover:bg-cyan-900/55 rounded-sm' if theme['is_dark'] else 'w-full h-12 text-base font-black bg-sky-100 text-sky-700 border border-sky-300 hover:bg-sky-200 rounded-sm')
                    ui.button('下载 .json 文件', icon='download', on_click=lambda: ui.download(json_str.encode('utf-8'), 'xui_backup.json')).props('flat').classes('w-full h-12 text-base font-black bg-emerald-950/45 text-emerald-300 border border-emerald-500/45 hover:bg-emerald-900/55 rounded-sm' if theme['is_dark'] else 'w-full h-12 text-base font-black bg-emerald-100 text-emerald-700 border border-emerald-300 hover:bg-emerald-200 rounded-sm')

            with ui.tab_panel(tab_import).classes('flex flex-col gap-6'):
                with ui.expansion('方式一：恢复 JSON 备份文件', icon='restore', value=False).classes(theme['panel_box']).props(f'header-class="{header_text_cls}"'):
                    with ui.column().classes('p-4 gap-4 w-full'):
                        import_text = ui.textarea(placeholder='粘贴备份 JSON...').classes('w-full h-32 font-mono text-xs').props(theme['input'])
                        with ui.row().classes('w-full gap-4 items-center'):
                            overwrite_chk = ui.checkbox('覆盖同名服务器', value=False).props('dense dark color=red' if theme['is_dark'] else 'dense color=red')
                            restore_key_chk = ui.checkbox('恢复 SSH 密钥', value=True).props('dense dark color=blue' if theme['is_dark'] else 'dense color=blue')
                            restore_sub_chk = ui.checkbox('恢复订阅设置', value=True).props('dense dark color=blue' if theme['is_dark'] else 'dense color=blue')

                        ui.label(
                            '可直接粘贴完整版的备份：已删功能留下的配置项会自动忽略；'
                            '本面板地址（manager_base_url）与探针密钥始终保留本地值，不会被旧面板覆盖。'
                            '若备份来自另一台面板，恢复后在本面板装一次探针即可拿到实时数据；'
                            '本面板的 agent 用独立名字，与完整版的探针可在同一台机器上并存。'
                        ).classes('text-xs leading-relaxed text-slate-500')

                        async def process_import():
                            try:
                                raw = import_text.value.strip()
                                data = json.loads(raw)
                                # 老格式允许直接是一个服务器数组，统一包成 dict 便于后面取字段
                                if not isinstance(data, dict):
                                    data = {'servers': data}
                                new_servers = data.get('servers') or []
                                if not isinstance(new_servers, list):
                                    safe_notify('备份格式不对：servers 不是列表', 'negative')
                                    return

                                added = 0
                                updated = 0
                                skipped = 0
                                touched = []
                                existing_map = {s['url']: i for i, s in enumerate(SERVERS_CACHE)}
                                for item in new_servers:
                                    # url 是服务器主键：探针上报、节点缓存、管理器实例全靠它定位。
                                    # 没有 url 的条目直接跳过，否则会往缓存里塞一条永远连不上的
                                    # 空壳记录，还会让侧边栏和仪表盘统计跟着一起错。
                                    if not isinstance(item, dict) or not item.get('url'):
                                        skipped += 1
                                        continue
                                    url = item['url']
                                    if url in existing_map:
                                        if overwrite_chk.value:
                                            SERVERS_CACHE[existing_map[url]] = item
                                            touched.append(item)
                                            updated += 1
                                    else:
                                        SERVERS_CACHE.append(item)
                                        existing_map[url] = len(SERVERS_CACHE) - 1
                                        touched.append(item)
                                        added += 1

                                # 老备份里 ssh_host 可能存的是域名，恢复时一并归位
                                if touched:
                                    await normalize_all_server_host_fields(servers=touched)

                                if restore_key_chk.value and data.get('global_ssh_key'):
                                    await save_global_key(data['global_ssh_key'])

                                dropped_keys = []
                                if restore_sub_chk.value:
                                    if isinstance(data.get('subscriptions'), list):
                                        SUBS_CACHE.clear()
                                        SUBS_CACHE.extend(data['subscriptions'])
                                    incoming_cfg = data.get('admin_config')
                                    if isinstance(incoming_cfg, dict):
                                        clean_cfg = {}
                                        for k, v in incoming_cfg.items():
                                            if k in _PANEL_IDENTITY_KEYS or k not in _LIVE_CONFIG_KEYS:
                                                dropped_keys.append(k)
                                            else:
                                                clean_cfg[k] = v
                                        ADMIN_CONFIG.update(clean_cfg)

                                await save_servers()
                                await save_subs()
                                await save_admin_config()
                                from app.ui.components.sidebar import render_sidebar_content

                                render_sidebar_content.refresh()

                                msg = f"恢复: +{added} / ~{updated}"
                                if skipped:
                                    msg += f"，跳过 {skipped} 条无 url 的记录"
                                if dropped_keys:
                                    msg += f"，忽略 {len(dropped_keys)} 个本版本不使用的配置项"
                                    logger.info(f"[Restore] 已忽略的 admin_config 键: {sorted(set(dropped_keys))}")
                                safe_notify(msg, 'positive')

                                # 跨面板导入时最容易踩的坑：备份来自另一台面板，那些机器上的
                                # 探针只上报给旧面板，本面板会一直显示「探针离线 (超时)」。
                                # 好消息是本面板的 agent 用的是独立名字（x-fusion-agent-lite /
                                # /root/x_fusion_agent_lite.py），在这里装探针不会覆盖旧面板的
                                # agent，两个面板可以各自拿到实时数据。这里明确提示一次。
                                old_base = str((data.get('admin_config') or {}).get('manager_base_url') or '')
                                cur_base = str(ADMIN_CONFIG.get('manager_base_url') or '')
                                if old_base and old_base.rstrip('/') != cur_base.rstrip('/'):
                                    safe_notify(
                                        f'备份来自另一台面板（{old_base}），已保留本面板地址'
                                        f'（{cur_base or "未设置"}）。这些机器上的探针目前只上报给旧面板，'
                                        f'本面板会显示「探针离线」；在本面板给它们装一次探针即可，'
                                        f'本面板的 agent 用独立名字，不会覆盖旧面板的探针，'
                                        f'也不影响 xray / x-ui 等代理服务，两个面板可以并存。',
                                        'warning', timeout=20000,
                                    )
                                d.close()
                            except Exception as e:
                                safe_notify(f"错误: {e}", 'negative')
                        ui.button('执行恢复', on_click=process_import).props('flat').classes(theme['action'])

                with ui.expansion('方式二：批量添加服务器', icon='playlist_add', value=True).classes(theme['panel_box']).props(f'header-class="{header_text_cls}"'):
                    with ui.column().classes('p-4 gap-4 w-full'):
                        ui.label('批量输入 (每行一个，支持 IP 或 IP:SSH端口)').classes('text-xs font-black text-cyan-500/70')
                        url_area = ui.textarea(placeholder='192.168.1.10\n192.168.1.11:2222\n...').classes('w-full h-32 font-mono text-sm').props(theme['input'])

                        with ui.grid().classes('w-full gap-2 grid-cols-2'):
                            def_ssh_user = ui.input('默认 SSH 用户', value=ADMIN_CONFIG.get('pref_ssh_user','root')).props(theme['input_dense'])
                            def_ssh_port = ui.input('默认 SSH 端口', value=ADMIN_CONFIG.get('pref_ssh_port','22')).props(theme['input_dense'])

                            def_auth = ui.select(['全局密钥', '独立密码'], value='全局密钥', label='认证').classes('col-span-2').props((theme['input_dense'] + ' options-dense'))
                            def_pwd = ui.input('SSH 密码').props(theme['input_dense']).classes('col-span-2').bind_visibility_from(def_auth, 'value', value='独立密码')

                        with ui.row().classes(theme['selector_bar']):
                            chk_probe = ui.checkbox('启用 Root 探针', value=False).props('dark dense' if theme['is_dark'] else 'dense').classes('text-emerald-300 font-bold' if theme['is_dark'] else 'text-emerald-700 font-bold')

                        async def run_batch_import():
                            ADMIN_CONFIG['pref_ssh_user'] = def_ssh_user.value
                            ADMIN_CONFIG['pref_ssh_port'] = def_ssh_port.value
                            await save_admin_config()

                            raw_text = url_area.value.strip()
                            if not raw_text:
                                safe_notify("请输入内容", "warning")
                                return

                            lines = [l.strip() for l in raw_text.split('\n') if l.strip()]
                            count = 0
                            existing_urls = {s['url'] for s in SERVERS_CACHE}
                            post_tasks = []

                            should_add_probe = chk_probe.value

                            for line in lines:
                                target_ssh_port = def_ssh_port.value

                                if '://' in line:
                                    final_url = line
                                    try:
                                        parsed = urlparse(line)
                                        name = parsed.hostname or line
                                        host_ip = parsed.hostname or line
                                    except:
                                        name = line
                                        host_ip = line
                                else:
                                    if ':' in line and not line.startswith('['):
                                        parts = line.split(':')
                                        host_ip = parts[0]
                                        target_ssh_port = parts[1]
                                    else:
                                        host_ip = line

                                    final_url = f"http://{host_ip}:{target_ssh_port}"
                                    name = host_ip

                                if final_url in existing_urls:
                                    continue

                                new_server = {
                                    'name': name,
                                    'group': '',
                                    'url': final_url,
                                    'ssh_host': host_ip,
                                    'ssh_user': def_ssh_user.value,
                                    'ssh_port': target_ssh_port,
                                    'ssh_auth_type': def_auth.value,
                                    'ssh_password': def_pwd.value,
                                    'ssh_key': '',
                                    'probe_installed': should_add_probe
                                }

                                SERVERS_CACHE.append(new_server)
                                existing_urls.add(final_url)
                                count += 1

                                post_tasks.append(fast_resolve_single_server(new_server))

                                if ADMIN_CONFIG.get('probe_enabled', False) and should_add_probe:
                                    post_tasks.append(install_probe_on_server(new_server))

                            if count > 0:
                                await save_servers()
                                from app.ui.components.sidebar import render_sidebar_content

                                render_sidebar_content.refresh()
                                safe_notify(f"成功添加 {count} 台服务器", 'positive')
                                d.close()

                                if post_tasks:
                                    safe_notify(f"正在后台处理 {len(post_tasks)} 个初始化任务...", "ongoing")

                                    async def _run_bg_tasks():
                                        await asyncio.gather(*post_tasks, return_exceptions=True)
                                    asyncio.create_task(_run_bg_tasks())

                            else:
                                safe_notify("未添加任何服务器 (可能已存在)", 'warning')

                        ui.button('确认批量添加', icon='add_box', on_click=run_batch_import).props('flat').classes(theme['action'] + (' h-10' if theme['is_dark'] else ' h-10'))
    d.open()
