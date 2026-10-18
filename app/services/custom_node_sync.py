"""自定义节点（一键部署产生的 Hy2 / Snell / XHTTP）的主机地址同步。

一键部署完成后，节点以 `_raw_link` 的形式存进服务器的 `custom_nodes`，脚本默认把
**部署当时**的公网 IP 写进链接。为了做到「换 IP 不断联」：
  1. 如果服务器绑定了 Cloudflare 主域名（`cf_primary_domain`），Hy2 / Snell 等直连
     节点的 `_raw_link` 主机优先使用该主域名。这样 VPS 换 IP 后只要 DNS 解析更新
     （面板自动跟随或用户改解析），客户端甚至无需刷新订阅即可无缝恢复连接。
  2. 如果服务器未绑定主域名（或取消了主域名），则使用服务器当前公网 IP，并在 IP
     变更时自动替换为新 IP。

注意：XHTTP 节点（`vless://uuid@优选域名:443...`）的外层主机是 CDN 优选域名，不是
机器本身的地址，因此对非 `hy2://` / `hysteria2://` / `snell://` 协议，仅当链接里的主机
是 IP 字面量时才做替换，绝不触碰优选域名。
"""

import ipaddress
import re

from app.core.logging import logger
from app.core.state import SERVERS_CACHE
from app.utils.network import extract_host, is_ip_literal

# scheme://[userinfo@]host[:port][rest]
_LINK_RE = re.compile(r'^([a-zA-Z][a-zA-Z0-9+.\-]*://)([^@/?#]*@)?(\[[^\]]*\]|[^:/?#]*)(:[^/?#]*)?(.*)$', re.S)

# vmess:// 的载荷是 base64，没有明文主机，不处理
_SKIP_SCHEMES = ('vmess://',)

# 直连型一键部署协议：链接里的 host 永远是这台 VPS 自己的地址（IP 或绑定的主域名），
# 不会是第三方 CDN 优选域名，因此可以在 IP <-> 主域名 之间双向同步。
_DIRECT_CUSTOM_SCHEMES = ('hy2://', 'hysteria2://', 'snell://')


def _is_public_ip(ip_str):
    if not ip_str or not is_ip_literal(ip_str):
        return False
    try:
        addr = ipaddress.ip_address(ip_str)
        return not (addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_unspecified)
    except ValueError:
        return False


def server_current_ip(srv):
    """服务器当前的 IP：优先 `ssh_host`（用户最后编辑的实际地址），其次 `url` 的主机。
    两者都不是 IP 字面量时返回空串。"""
    if not isinstance(srv, dict):
        return ''
    ssh_host = str(srv.get('ssh_host') or '').strip().strip('[]')
    if ssh_host and is_ip_literal(ssh_host):
        return ssh_host
    url_host = extract_host(srv.get('url')).strip('[]')
    if url_host and is_ip_literal(url_host):
        return url_host
    return ''


def server_preferred_host(srv, fallback_ip=None):
    """自定义节点对外应使用的主机名：
    1. 优先使用服务器绑定的 `cf_primary_domain`（套了域名就用域名）；
    2. 未绑定主域名时，使用 `fallback_ip` 或服务器当前的公网 IP。
    """
    if not isinstance(srv, dict):
        return ''
    cf_domain = str(srv.get('cf_primary_domain') or '').strip().strip('[]')
    if cf_domain:
        return cf_domain

    ip_candidate = str(fallback_ip or server_current_ip(srv) or '').strip().strip('[]')
    if _is_public_ip(ip_candidate):
        return ip_candidate
    return ''


def rewrite_link_host(link, new_host):
    """把分享链接的主机换成 new_host（可以是主域名，也可以是公网 IP）。
    返回 (新链接, 是否改动)。

    规则：
      - `hy2://` / `hysteria2://` / `snell://`：其 host 必然是 VPS 自身地址，
        无论当前是 IP 还是旧主域名，都允许替换成 `new_host`（新主域名或当前 IP）。
      - 其它协议（如 `vless://`）：仅当链接当前 host 是 IP 字面量时才替换，
        绝不碰 XHTTP 等写入的 CDN 优选域名。
    """
    if not isinstance(link, str) or not link or not new_host:
        return link, False
    lower = link.lower()
    if lower.startswith(_SKIP_SCHEMES):
        return link, False

    m = _LINK_RE.match(link)
    if not m:
        return link, False
    scheme, userinfo, host, port, rest = m.groups()

    bare = host.strip('[]')
    target = str(new_host).strip().strip('[]')
    if not bare or not target or bare == target:
        return link, False

    is_direct_scheme = lower.startswith(_DIRECT_CUSTOM_SCHEMES)
    bare_is_ip = is_ip_literal(bare)
    target_is_ip = is_ip_literal(target)

    # 非 Hy2/Snell 节点，若原本写的是域名（例如 XHTTP 的优选域名），绝不替换
    if not is_direct_scheme and not bare_is_ip:
        return link, False

    # 如果两边都是 IP 字面量，保持同 IP 协议族（IPv4 <-> IPv4, IPv6 <-> IPv6）才替换
    if bare_is_ip and target_is_ip:
        try:
            if ipaddress.ip_address(bare).version != ipaddress.ip_address(target).version:
                return link, False
        except ValueError:
            return link, False

    formatted_host = f'[{target}]' if (target_is_ip and ':' in target) else target
    return f"{scheme}{userinfo or ''}{formatted_host}{port or ''}{rest}", True


def sync_custom_node_hosts(srv, new_ip=None):
    """校正单台服务器 `custom_nodes` 里 `_raw_link` 的主机地址。返回改动的节点数。

    - 若服务器绑定了 `cf_primary_domain`，节点主机统一同步为该主域名；
    - 若未绑定主域名，则同步为 `new_ip`（未传时取服务器当前公网 IP）。
    **不落盘**——调用方负责 `save_single_server` / `save_servers`。
    """
    if not isinstance(srv, dict):
        return 0
    nodes = srv.get('custom_nodes')
    if not isinstance(nodes, list) or not nodes:
        return 0

    target_host = server_preferred_host(srv, fallback_ip=new_ip)
    if not target_host:
        return 0

    changed = 0
    for node in nodes:
        if not isinstance(node, dict):
            continue
        old_link = node.get('_raw_link')
        new_link, ok = rewrite_link_host(old_link, target_host)
        if ok:
            logger.info(
                f"🔄 [自定义节点地址同步] {srv.get('name', 'Unknown')} / {node.get('remark', '--')}: "
                f"{extract_host(old_link)} -> {target_host}"
            )
            node['_raw_link'] = new_link
            changed += 1
    return changed


def sync_all_custom_node_hosts():
    """遍历所有服务器做一次校正，返回被改动的服务器列表（调用方负责落库）。"""
    touched = []
    for srv in SERVERS_CACHE:
        try:
            if sync_custom_node_hosts(srv):
                touched.append(srv)
        except Exception as e:
            logger.warning(f"⚠️ [自定义节点地址同步] {srv.get('name', '--') if isinstance(srv, dict) else '--'} 跳过: {e}")
    return touched

