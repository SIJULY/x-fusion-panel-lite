"""VPS 换 IP 后的全自动跟随。

探针每次推送都是 VPS 自己发起的 HTTP 请求，面板看到的**源地址就是这台机器当前的
公网出口 IP**。当它和面板记录的 IP 不一致时，说明机器换了 IP（云厂商后台更换、
重装后换 IP 等），这里自动完成整套收尾：

  1. 校验：新 IP 的 SSH 端口能连通，且旧 IP 的 SSH 端口连不通。
     这样可以排除「多 IP / NAT 出口与入口不一致」「探针走代理」等误判场景。
  2. 绑定了 Cloudflare 主域名的，先把 A 记录改成新 IP；改不成就整个放弃。
     否则定时的域名同步任务会读到旧 A 记录，把刚更新的 IP 又改回去。
  3. 更新 `url` / `ssh_host`，迁移两个以 url 为键的缓存和订阅里的节点 key。
  4. 校正一键部署节点（Hy2 / Snell / XHTTP）`_raw_link` 里写死的旧 IP。
  5. 落库，并（配置了的话）发一条 Telegram 通知。

保守原则：任何一步不满足就什么都不改，下个冷却周期再试。
"""

import asyncio
import ipaddress
import time
from urllib.parse import urlparse, urlunparse

from app.core.logging import logger
from app.core.state import ADMIN_CONFIG, NODES_DATA, PROBE_DATA_CACHE
from app.services.custom_node_sync import server_current_ip, sync_custom_node_hosts
from app.storage.repositories import save_single_server, save_subs
from app.utils.network import is_ip_literal

# 同一台服务器两次校验之间的最短间隔（秒）。探针每几分钟推一次，
# 不能每次推送都去做 TCP 探测；校验失败的机器也靠它退避。
FOLLOW_COOLDOWN = 600
TCP_CHECK_TIMEOUT = 5.0
PREV_URLS_KEEP = 5

_LAST_CHECK = {}
_RUNNING = set()


def auto_follow_enabled():
    """设置页的开关，默认开启。"""
    return bool(ADMIN_CONFIG.get('auto_follow_ip', True))


def _parse_ip(value):
    try:
        return ipaddress.ip_address(str(value or '').strip().strip('[]'))
    except ValueError:
        return None


def _is_public(addr):
    return addr is not None and addr.is_global


def pick_client_ip(request):
    """取探针请求的公网源 IP；拿不到可信的公网地址时返回空串。

    面板跑在 Docker 里、前面还有 Caddy：Caddy 以宿主机公网 IP 反向代理到
    面板端口，直连对端（request.client.host）经宿主机 hairpin NAT 后恒等于
    面板本机公网 IP，根本不是探针的 IP——以前这里优先采信对端，就是 DNS 被
    反复改成面板本机 IP 的根因。真实客户端 IP 由 Caddy 写在 X-Forwarded-For
    里，因此优先取 XFF 的**第一项**（原始客户端；代理链上后加的项只会出现在
    后面），XFF 为空时才回落到对端地址。
    """
    try:
        xff = request.headers.get('X-Forwarded-For', '') or ''
        for part in (p.strip() for p in xff.split(',') if p.strip()):
            cand = _parse_ip(part)
            if _is_public(cand):
                return str(cand)
        peer = _parse_ip(request.client.host if request.client else '')
        if _is_public(peer):
            return str(peer)
    except Exception:
        pass
    return ''


def detect_ip_change(srv, client_ip):
    """面板记录的 IP 与探针源 IP 不一致时返回旧 IP，否则返回空串。"""
    new_addr = _parse_ip(client_ip)
    if not _is_public(new_addr):
        return ''
    old_ip = server_current_ip(srv)
    old_addr = _parse_ip(old_ip)
    if old_addr is None or old_addr == new_addr:
        return ''
    # 记录的是内网地址（走 VPN / 跳板）：它本来就不是公网 IP，不能拿来比
    if not _is_public(old_addr):
        return ''
    # IPv4 / IPv6 不同版本：多半只是探针换了出口协议，不是换 IP
    if old_addr.version != new_addr.version:
        return ''
    return old_ip


async def _tcp_open(host, port, timeout=TCP_CHECK_TIMEOUT):
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
    except Exception:
        return False
    try:
        writer.close()
        await writer.wait_closed()
    except Exception:
        pass
    return True


def _ssh_port(srv):
    try:
        port = int(str(srv.get('ssh_port') or 22).strip())
        if 0 < port < 65536:
            return port
    except (TypeError, ValueError):
        pass
    return 22


async def _update_cloudflare(srv, old_ip, new_ip):
    """让主域名的 A 记录指向新 IP。返回 (是否可以继续, 说明)。"""
    domain = str(srv.get('cf_primary_domain') or '').strip().lower().rstrip('.')
    if not domain:
        return True, ''

    from app.services.cloudflare import CloudflareHandler
    cf = CloudflareHandler()
    if not cf.token:
        return False, f'已绑定主域名 {domain} 但没有配置 Cloudflare Token，无法同步 A 记录'

    ok, cur = await cf.get_a_record_ip_by_domain(domain)
    if ok and cur == new_ip:
        return True, ''
    if not ok or cur != old_ip:
        return False, f'主域名 {domain} 的 A 记录是 {cur}，既不是旧 IP 也不是新 IP，不自动改动'

    ok, records = await cf.list_a_records_by_ip(old_ip)
    if not ok:
        return False, f'查询 Cloudflare 记录失败: {records}'
    rec = next((r for r in records if str(r.get('name') or '').lower().rstrip('.') == domain), None)
    if not rec:
        return False, f'没找到 {domain} 对应的 A 记录'

    ok, detail = await cf.update_a_record(
        rec['id'], rec['name'], rec['zone_name'], new_ip, proxied=rec.get('proxied', False)
    )
    if not ok:
        return False, f'更新 A 记录失败: {detail}'
    logger.info(f"☁️ [IP自动跟随] Cloudflare {domain}: {old_ip} -> {new_ip}")
    return True, ''


def _rebuild_url(old_url, new_ip):
    """把 url 的 IP 主机换成新 IP，保留端口 / 认证信息；主机不是 IP 字面量时原样返回。"""
    parsed = urlparse(old_url)
    host = parsed.hostname
    if not host or not is_ip_literal(host):
        return old_url
    netloc = f'[{new_ip}]' if ':' in new_ip else new_ip
    if parsed.port:
        netloc = f'{netloc}:{parsed.port}'
    if parsed.username:
        auth = parsed.username
        if parsed.password:
            auth = f'{auth}:{parsed.password}'
        netloc = f'{auth}@{netloc}'
    return urlunparse(parsed._replace(netloc=netloc))


def apply_new_ip(srv, new_ip):
    """把服务器记录整体切到新 IP（纯内存，不落库）。返回 url 是否变化。"""
    old_url = srv.get('url') or ''
    new_url = _rebuild_url(old_url, new_ip) if old_url else old_url

    if new_url != old_url:
        if old_url in PROBE_DATA_CACHE:
            PROBE_DATA_CACHE[new_url] = PROBE_DATA_CACHE.pop(old_url)
        if old_url in NODES_DATA:
            NODES_DATA[new_url] = NODES_DATA.pop(old_url)
        from app.services.sub_pipeline import migrate_sub_node_keys
        migrate_sub_node_keys(old_url, new_url)

        # agent 的上报地址是装探针时烧进去的，换 IP 后仍带着旧 url。
        # 记下旧 url，probe_push_data 才能继续把它认成这台服务器。
        prev = [u for u in (srv.get('_prev_urls') or []) if u and u != new_url]
        if old_url not in prev:
            prev.append(old_url)
        srv['_prev_urls'] = prev[-PREV_URLS_KEEP:]
        srv['url'] = new_url

    ssh_host = str(srv.get('ssh_host') or '').strip()
    if ssh_host and is_ip_literal(ssh_host):
        srv['ssh_host'] = new_ip

    sync_custom_node_hosts(srv, new_ip)
    return new_url != old_url


async def follow_ip_change(srv, client_ip):
    """校验并执行一次 IP 跟随。返回是否改动。"""
    old_ip = detect_ip_change(srv, client_ip)
    if not old_ip:
        return False

    name = srv.get('name', 'Unknown')
    key = id(srv)
    if key in _RUNNING:
        return False
    _RUNNING.add(key)
    try:
        port = _ssh_port(srv)
        new_ok, old_ok = await asyncio.gather(_tcp_open(client_ip, port), _tcp_open(old_ip, port))
        if not new_ok:
            logger.info(f"🔎 [IP自动跟随] {name}: 探针源 IP {client_ip} 的 SSH 端口 {port} 不通，视为出口 IP，不改动")
            return False
        if old_ok:
            logger.info(f"🔎 [IP自动跟随] {name}: 旧 IP {old_ip} 的 SSH 端口 {port} 仍可连，疑似多 IP，不改动")
            return False

        can_go, reason = await _update_cloudflare(srv, old_ip, client_ip)
        if not can_go:
            logger.warning(f"⚠️ [IP自动跟随] {name}: {reason}")
            return False

        # 校验期间用户可能已经手动改过：以当前记录为准再核对一次
        if server_current_ip(srv) != old_ip:
            return False

        apply_new_ip(srv, client_ip)
        await save_single_server(srv)
        await save_subs()
        logger.info(f"✅ [IP自动跟随] {name}: {old_ip} -> {client_ip}，订阅与节点链接已更新")

        try:
            if ADMIN_CONFIG.get('tg_bot_token') and ADMIN_CONFIG.get('tg_chat_id'):
                from app.api.notifications import send_telegram_message
                await send_telegram_message(
                    f"🔄 服务器 IP 已自动更新\n\n🖥️ 名称: {name}\n📍 {old_ip} -> {client_ip}\n"
                    "订阅里的节点链接已同步，客户端刷新订阅即可。"
                )
        except Exception as e:
            logger.warning(f"⚠️ [IP自动跟随] {name} Telegram 通知失败: {e}")
        return True
    except Exception as e:
        logger.warning(f"⚠️ [IP自动跟随] {name} 跳过: {e}")
        return False
    finally:
        _RUNNING.discard(key)


def maybe_follow_ip_change(srv, request):
    """探针推送入口调用：廉价地判断一下，需要时才排一个后台任务。同步函数、不阻塞。"""
    if not auto_follow_enabled() or not isinstance(srv, dict):
        return
    client_ip = pick_client_ip(request)
    if not client_ip or not detect_ip_change(srv, client_ip):
        return

    key = id(srv)
    now = time.time()
    if key in _RUNNING or now - _LAST_CHECK.get(key, 0) < FOLLOW_COOLDOWN:
        return
    _LAST_CHECK[key] = now
    asyncio.create_task(follow_ip_change(srv, client_ip))

