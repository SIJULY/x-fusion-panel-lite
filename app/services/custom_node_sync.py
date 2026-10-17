"""自定义节点（一键部署产生的 Hy2 / Snell / XHTTP）的主机地址校正。

一键部署完成后，节点以 `_raw_link` 的形式存进服务器的 `custom_nodes`，链接里的
主机是**部署当时**的公网 IP。订阅下发 / 复制链接时直接使用 `_raw_link`，
所以机器在云厂商后台换了 IP、面板里的 `ssh_host` / `url` 也跟着更新之后，
这些链接里的旧 IP 并不会自己变——节点就这样不通了。

这里提供两个函数：
  - `rewrite_link_host`：把分享链接里的主机换成新 IP（只处理 IP 字面量）。
  - `sync_custom_node_hosts`：按服务器当前 IP 校正它名下所有自定义节点。幂等，
    所以对「早就已经过期」的旧节点同样有效。

只替换 IP 字面量、不碰域名：XHTTP 的链接里写的是优选域名，那不是机器 IP。
`custom_nodes` 都是在本机上一键部署出来的，链接里的 IP 字面量就是本机 IP。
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


def rewrite_link_host(link, new_ip):
    """把分享链接的主机换成 new_ip。返回 (新链接, 是否改动)。

    仅当链接里的主机是 IP 字面量且与 new_ip 不同时才替换；域名、vmess、
    无法解析的链接原样返回。
    """
    if not isinstance(link, str) or not link or not new_ip:
        return link, False
    if link.lower().startswith(_SKIP_SCHEMES):
        return link, False

    m = _LINK_RE.match(link)
    if not m:
        return link, False
    scheme, userinfo, host, port, rest = m.groups()

    bare = host.strip('[]')
    if not bare or not is_ip_literal(bare) or bare == new_ip:
        return link, False

    # 只在同一 IP 版本之间替换：链接是 IPv4、新地址是 IPv6（或反过来）时，
    # 说明 SSH 走的不是节点对外的那个地址，硬换只会把好节点改坏
    try:
        if ipaddress.ip_address(bare).version != ipaddress.ip_address(new_ip).version:
            return link, False
    except ValueError:
        return link, False

    new_host = f'[{new_ip}]' if ':' in new_ip else new_ip
    return f"{scheme}{userinfo or ''}{new_host}{port or ''}{rest}", True


def sync_custom_node_hosts(srv, new_ip=None):
    """校正单台服务器 `custom_nodes` 里 `_raw_link` 的 IP。返回改动的节点数。

    `new_ip` 不传时取服务器当前 IP；拿不到 IP（纯域名服务器）就什么都不做。
    **不落盘**——调用方负责 `save_single_server` / `save_servers`。
    """
    if not isinstance(srv, dict):
        return 0
    nodes = srv.get('custom_nodes')
    if not isinstance(nodes, list) or not nodes:
        return 0

    new_ip = (new_ip or server_current_ip(srv) or '').strip().strip('[]')
    if not new_ip or not is_ip_literal(new_ip):
        return 0
    # SSH 主机是内网 / 回环地址时（走 VPN、跳板、NAT），它不是节点对外的地址，不能拿来改链接
    try:
        addr = ipaddress.ip_address(new_ip)
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_unspecified:
            return 0
    except ValueError:
        return 0

    changed = 0
    for node in nodes:
        if not isinstance(node, dict):
            continue
        new_link, ok = rewrite_link_host(node.get('_raw_link'), new_ip)
        if ok:
            logger.info(
                f"🔄 [自定义节点IP同步] {srv.get('name', 'Unknown')} / {node.get('remark', '--')}: "
                f"{extract_host(node.get('_raw_link'))} -> {new_ip}"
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
            logger.warning(f"⚠️ [自定义节点IP同步] {srv.get('name', '--') if isinstance(srv, dict) else '--'} 跳过: {e}")
    return touched
