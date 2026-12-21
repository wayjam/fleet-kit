"""`fleet profile` and `fleet xray-uri`.

Builds client connection profiles by combining nix-eval'd module config with
sops-decrypted host secrets, for xray (vless/shadowsocks/reality), sing-box
(shadowsocks), hysteria2, and wireguard backends.
"""

import base64
import json
from shutil import which
from subprocess import run as _run
from urllib.parse import quote, urlencode, urlparse

from common import die
from nix import (
    host_target,
    load_host_secrets,
    maybe_nix_eval_json,
    secret_key_from_runtime_path,
    secret_value,
)


def reality_public_key(secrets, private_key_path):
    private_key_name = secret_key_from_runtime_path(private_key_path)
    candidates = []
    if private_key_name:
        candidates.append(private_key_name.replace("_private_key", "_public_key"))
    candidates.extend(["xray_reality_public_key", "reality_public_key"])
    for key in candidates:
        value = secrets.get(key)
        if value:
            return str(value).strip()
    die("missing Reality public key in decrypted secrets")


def xray_inbounds(host):
    return maybe_nix_eval_json(f".#nixosConfigurations.{host}.config.my.proxy.xray.inbounds") or {}


def hy2_config(host):
    cfg = maybe_nix_eval_json(f".#nixosConfigurations.{host}.config.my.proxy.hy2") or {}
    if not cfg.get("enable"):
        return {}
    return cfg


def sing_box_shadowsocks_inbounds(host):
    cfg = maybe_nix_eval_json(f".#nixosConfigurations.{host}.config.my.proxy.singBox") or {}
    if not cfg.get("enable"):
        return {}
    return cfg.get("shadowsocksInbounds") or {}


def wireguard_interfaces(host):
    return maybe_nix_eval_json(f".#nixosConfigurations.{host}.config.my.vpn.wireguard.interfaces") or {}


def xhttp_profile_settings(host, inbound_name, inbound, secrets):
    xhttp = inbound.get("xhttp") or {}
    settings = dict(xhttp.get("settings") or {})

    path = xhttp.get("path") or settings.get("path") or ""
    path_file = xhttp.get("pathFile")
    if path_file:
        path = secret_value(secrets, path_file, f"{host}.{inbound_name}.xhttp")
    if path:
        settings["path"] = path

    host_name = xhttp.get("host") or settings.get("host") or ""
    if host_name:
        settings["host"] = host_name

    mode = xhttp.get("mode") or settings.get("mode") or "auto"
    settings["mode"] = mode

    return {
        "path": path,
        "host": host_name,
        "mode": mode,
        "settings": settings,
        "downloadAddress": xhttp.get("downloadAddress"),
        "downloadPort": xhttp.get("downloadPort") or inbound.get("listenPort"),
    }


def _client_address(inbound, default_address):
    return inbound.get("clientAddress") or default_address


def _client_port(inbound):
    return inbound.get("clientPort", inbound.get("listenPort"))


def _tls_info(inbound, client_address):
    tls = inbound.get("tls") or {}
    if not tls.get("enable"):
        return None
    alpn = tls.get("alpn") or ["h2", "http/1.1"]
    info = {
        "sni": tls.get("serverName") or client_address or "",
        "alpn": alpn,
    }
    ech = tls.get("ech") or {}
    if ech.get("enable"):
        ech_info = {"enable": True}
        if ech.get("config"):
            ech_info["config"] = ech["config"]
        elif ech.get("queryServerName"):
            ech_info["queryServerName"] = ech["queryServerName"]
        info["ech"] = ech_info
    return info


def _encryption_value(host, inbound_name, inbound, secrets):
    enc_file = inbound.get("encryptionFile")
    if enc_file:
        return secret_value(secrets, enc_file, f"{host}.{inbound_name}.encryption")
    return inbound.get("encryption") or "none"


def _vless_uri_from_parts(address, port, uuid, label, query):
    query_string = urlencode(query, doseq=True)
    return f"vless://{quote(uuid, safe='')}@{address}:{port}?{query_string}#{quote(label)}"


def vless_uri(host, host_address, inbound_name, inbound, secrets, fingerprint, profile_name=None):
    uuid = secret_value(secrets, inbound.get("uuidFile"), f"{host}.{inbound_name}")
    label = profile_name or f"{host}-{inbound_name}"
    address = _client_address(inbound, host_address)
    query = {
        "type": inbound.get("transport", "tcp"),
        "encryption": _encryption_value(host, inbound_name, inbound, secrets),
    }

    flow = inbound.get("flow")
    if flow:
        query["flow"] = flow

    if inbound.get("transport") == "xhttp":
        xhttp = xhttp_profile_settings(host, inbound_name, inbound, secrets)
        if xhttp["path"]:
            query["path"] = xhttp["path"]
        query["mode"] = xhttp["mode"]
        if xhttp["host"]:
            query["host"] = xhttp["host"]

    reality = inbound.get("reality") or {}
    tls_info = _tls_info(inbound, address)
    if reality.get("enable"):
        server_names = reality.get("serverNames") or []
        short_ids = reality.get("shortIds") or []
        query.update(
            {
                "security": "reality",
                "pbk": reality_public_key(secrets, reality.get("privateKeyFile")),
                "fp": fingerprint,
            }
        )
        if server_names:
            query["sni"] = server_names[0]
        if short_ids and short_ids[0]:
            query["sid"] = short_ids[0]
    elif tls_info:
        query.update(
            {
                "security": "tls",
                "fp": fingerprint,
            }
        )
        if tls_info["sni"]:
            query["sni"] = tls_info["sni"]
        if tls_info["alpn"]:
            query["alpn"] = ",".join(tls_info["alpn"])
        ech = tls_info.get("ech") or {}
        if ech.get("enable"):
            if ech.get("config"):
                query["ech"] = ech["config"]
            elif ech.get("queryServerName"):
                query["ech"] = ech["queryServerName"]
    else:
        query["security"] = "none"

    return _vless_uri_from_parts(address, _client_port(inbound), uuid, label, query)


def _xhttp_split_entry(host, up_entry, down_entry, profile_name=None):
    label = profile_name or f"{host}-xhttp-split"
    up_xhttp = up_entry.get("xhttp") or {}
    down_xhttp = down_entry.get("xhttp") or {}

    up_mode = "packet-up" if up_xhttp.get("mode") in (None, "", "auto") else up_xhttp["mode"]
    down_mode = "stream-one" if down_xhttp.get("mode") in (None, "", "auto") else down_xhttp["mode"]

    download_settings = {
        "address": down_entry["address"],
        "port": down_entry["port"],
        "network": "xhttp",
        "security": down_entry["security"],
        "xhttpSettings": {
            "mode": down_mode,
        },
    }
    if down_xhttp.get("path"):
        download_settings["xhttpSettings"]["path"] = down_xhttp["path"]
    if down_xhttp.get("host"):
        download_settings["xhttpSettings"]["host"] = down_xhttp["host"]

    if down_entry.get("reality"):
        r = down_entry["reality"]
        reality_settings = {
            "fingerprint": r.get("fingerprint") or "chrome",
            "publicKey": r.get("publicKey") or "",
        }
        if r.get("sni"):
            reality_settings["serverName"] = r["sni"]
        if r.get("shortId"):
            reality_settings["shortId"] = r["shortId"]
        download_settings["realitySettings"] = reality_settings
    elif down_entry.get("tls"):
        t = down_entry["tls"]
        tls_settings = {}
        if t.get("sni"):
            tls_settings["serverName"] = t["sni"]
        if t.get("alpn"):
            tls_settings["alpn"] = t["alpn"]
        download_settings["tlsSettings"] = tls_settings

    extra = {"downloadSettings": download_settings}

    query = {
        "type": "xhttp",
        "encryption": up_entry.get("encryption") or "none",
        "mode": up_mode,
        "extra": json.dumps(extra, separators=(",", ":")),
    }
    if up_xhttp.get("path"):
        query["path"] = up_xhttp["path"]
    if up_xhttp.get("host"):
        query["host"] = up_xhttp["host"]

    if up_entry.get("reality"):
        r = up_entry["reality"]
        query.update(
            {
                "security": "reality",
                "pbk": r.get("publicKey") or "",
                "fp": r.get("fingerprint") or "chrome",
            }
        )
        if r.get("sni"):
            query["sni"] = r["sni"]
        if r.get("shortId"):
            query["sid"] = r["shortId"]
    elif up_entry.get("tls"):
        t = up_entry["tls"]
        query.update(
            {
                "security": "tls",
                "fp": up_entry.get("fingerprint") or "chrome",
            }
        )
        if t.get("sni"):
            query["sni"] = t["sni"]
        if t.get("alpn"):
            # Prefer h2 for Cloudflare xHTTP uplink
            query["alpn"] = "h2" if "h2" in t["alpn"] else ",".join(t["alpn"])
        ech = t.get("ech") or {}
        if ech.get("enable"):
            if ech.get("config"):
                query["ech"] = ech["config"]
            elif ech.get("queryServerName"):
                query["ech"] = ech["queryServerName"]
    else:
        query["security"] = "none"

    return {
        "kind": "xray-xhttp-split",
        "name": "xhttp-split",
        "protocol": "vless",
        "transport": "xhttp",
        "address": up_entry["address"],
        "port": up_entry["port"],
        "uuid": up_entry["uuid"],
        "encryption": up_entry.get("encryption") or "none",
        "upName": up_entry["name"],
        "downName": down_entry["name"],
        "uplink": {
            "address": up_entry["address"],
            "port": up_entry["port"],
            "security": up_entry["security"],
            "mode": up_mode,
            "path": up_xhttp.get("path") or "",
            "host": up_xhttp.get("host") or "",
            "tls": up_entry.get("tls"),
            "reality": up_entry.get("reality"),
            "fingerprint": up_entry.get("fingerprint") or "chrome",
        },
        "downlink": {
            "address": down_entry["address"],
            "port": down_entry["port"],
            "security": down_entry["security"],
            "mode": down_mode,
            "path": down_xhttp.get("path") or "",
            "host": down_xhttp.get("host") or "",
            "tls": down_entry.get("tls"),
            "reality": down_entry.get("reality"),
            "fingerprint": down_entry.get("fingerprint") or "chrome",
        },
        "uri": _vless_uri_from_parts(up_entry["address"], up_entry["port"], up_entry["uuid"], label, query),
    }


def ss_uri(host, host_address, inbound_name, inbound, secrets, profile_name=None):
    password = secret_value(secrets, inbound.get("passwordFile"), f"{host}.{inbound_name}")
    label = profile_name or f"{host}-{inbound_name}"
    userinfo = base64.urlsafe_b64encode(f"{inbound['method']}:{password}".encode()).decode().rstrip("=")
    return f"ss://{userinfo}@{host_address}:{_client_port(inbound)}#{quote(label)}"


def xray_profile_entries(host, host_address, secrets, args):
    inbounds = xray_inbounds(args.host)
    entries = []

    for name, inbound in inbounds.items():
        if args.inbound is not None and args.inbound != name:
            continue

        inbound_type = inbound.get("type")
        address = _client_address(inbound, host_address)
        base = {
            "kind": "xray",
            "name": name,
            "tag": inbound.get("tag"),
            "protocol": inbound_type,
            "address": address,
            "port": _client_port(inbound),
        }

        if inbound_type == "vless":
            uuid = secret_value(secrets, inbound.get("uuidFile"), f"{host}.{name}")
            reality = inbound.get("reality") or {}
            tls_info = _tls_info(inbound, address)
            security = "reality" if reality.get("enable") else ("tls" if tls_info else "none")
            entry = {
                **base,
                "uuid": uuid,
                "encryption": _encryption_value(host, name, inbound, secrets),
                "flow": inbound.get("flow") or "",
                "transport": inbound.get("transport", "tcp"),
                "security": security,
                "fingerprint": args.fingerprint,
                "uri": vless_uri(host, host_address, name, inbound, secrets, args.fingerprint, args.name),
            }
            if inbound.get("transport") == "xhttp":
                entry["xhttp"] = xhttp_profile_settings(host, name, inbound, secrets)
            if tls_info:
                entry["tls"] = tls_info
            if reality.get("enable"):
                server_names = reality.get("serverNames") or []
                short_ids = reality.get("shortIds") or []
                entry["reality"] = {
                    "dest": reality.get("dest"),
                    "sni": server_names[0] if server_names else "",
                    "serverNames": server_names,
                    "publicKey": reality_public_key(secrets, reality.get("privateKeyFile")),
                    "shortId": short_ids[0] if short_ids else "",
                    "shortIds": short_ids,
                    "fingerprint": args.fingerprint,
                }
            entries.append(entry)
        elif inbound_type == "shadowsocks":
            entry = {
                **base,
                "method": inbound.get("method"),
                "network": inbound.get("network"),
                "uri": ss_uri(host, address, name, inbound, secrets, args.name),
            }
            entries.append(entry)

    if args.inbound and not entries:
        die(f"missing Xray inbound {args.inbound!r} on host {args.host}")

    # Auto-append a merged split xHTTP profile for either:
    # 1) single inbound with xhttp.downloadAddress set (shared session table, recommended), or
    # 2) paired xhttp-up + xhttp-down inbounds.
    if args.inbound is None:
        xhttp_entries = [e for e in entries if e["kind"] == "xray" and e.get("transport") == "xhttp"]
        single_splits = [e for e in xhttp_entries if (e.get("xhttp") or {}).get("downloadAddress")]
        if single_splits:
            for up in single_splits:
                up_xhttp = up.get("xhttp") or {}
                up_sni = (up.get("tls") or {}).get("sni") or up["address"]
                up_copy = {
                    **up,
                    "xhttp": {
                        **up_xhttp,
                        "host": up_xhttp.get("host") or up_sni,
                    },
                }
                down_addr = up_xhttp["downloadAddress"]
                down_port = up_xhttp.get("downloadPort") or up["port"]
                down_copy = {
                    **up,
                    "address": down_addr,
                    "port": down_port,
                    "xhttp": {
                        **up_xhttp,
                        "host": "",
                        "mode": "stream-one",
                    },
                }
                if down_copy.get("tls"):
                    down_tls = dict(down_copy["tls"])
                    down_tls["sni"] = down_addr
                    down_tls.pop("ech", None)
                    down_copy["tls"] = down_tls
                entries.append(_xhttp_split_entry(host, up_copy, down_copy, args.name))
        else:
            by_name = {e["name"]: e for e in xhttp_entries}
            if "xhttp-up" in by_name and "xhttp-down" in by_name:
                entries.append(_xhttp_split_entry(host, by_name["xhttp-up"], by_name["xhttp-down"], args.name))

    return entries


def sing_box_profile_entries(host, host_address, secrets, args):
    inbounds = sing_box_shadowsocks_inbounds(args.host)
    entries = []

    for name, inbound in inbounds.items():
        if args.inbound is not None and args.inbound != name:
            continue

        entries.append(
            {
                "kind": "sing-box",
                "name": name,
                "tag": inbound.get("tag"),
                "protocol": "shadowsocks",
                "address": host_address,
                "port": inbound.get("listenPort"),
                "method": inbound.get("method"),
                "network": inbound.get("network"),
                "uri": ss_uri(host, host_address, name, inbound, secrets, args.name),
            }
        )

    if args.inbound and not entries:
        die(f"missing sing-box Shadowsocks inbound {args.inbound!r} on host {args.host}")
    return entries


def derive_wireguard_public_key(private_key):
    if not which("wg"):
        return None
    result = _run(
        ["wg", "pubkey"],
        input=private_key,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def wireguard_profile_entries(host, host_address, secrets, args):
    interfaces = wireguard_interfaces(host)
    entries = []
    for name, interface in interfaces.items():
        if args.interface is not None and args.interface != name:
            continue

        private_key_name = secret_key_from_runtime_path(interface.get("privateKeyFile"))
        private_key = secrets.get(private_key_name, "") if private_key_name else ""
        public_key = derive_wireguard_public_key(str(private_key).strip()) if private_key else None
        entries.append(
            {
                "kind": "wireguard",
                "name": name,
                "address": host_address,
                "ips": interface.get("ips") or [],
                "listenPort": interface.get("listenPort"),
                "mtu": interface.get("mtu"),
                "privateKeySecret": private_key_name,
                "publicKey": public_key,
                "peers": interface.get("peers") or [],
            }
        )

    if args.interface and not entries:
        die(f"missing WireGuard interface {args.interface!r} on host {args.host}")
    return entries


def hy2_sni(cfg):
    masquerade_url = ((cfg.get("masquerade") or {}).get("proxy") or {}).get("url") or ""
    if not masquerade_url:
        return ""
    parsed = urlparse(masquerade_url)
    return parsed.hostname or ""


def hy2_uri(host, host_address, cfg, secrets, profile_name=None):
    password = secret_value(secrets, cfg.get("passwordFile"), f"{host}.hy2")
    label = profile_name or f"{host}-hy2"
    query = {}
    port_hopping = cfg.get("portHopping") or {}
    port = cfg["listenPort"]
    if port_hopping.get("enable"):
        port = f"{port_hopping['from']}-{port_hopping['to']}"
        if port_hopping.get("hopInterval"):
            query["hopInterval"] = port_hopping["hopInterval"]

    sni = hy2_sni(cfg)
    if sni:
        query["sni"] = sni
    if (cfg.get("client") or {}).get("insecure"):
        query["insecure"] = "1"

    obfs_password_file = cfg.get("obfsPasswordFile")
    if obfs_password_file:
        query["obfs"] = "salamander"
        query["obfs-password"] = secret_value(secrets, obfs_password_file, f"{host}.hy2.obfs")

    query_string = urlencode(query)
    suffix = f"?{query_string}" if query_string else ""
    return f"hysteria2://{quote(password, safe='')}@{host_address}:{port}/{suffix}#{quote(label)}"


def hy2_profile_entries(host, host_address, secrets, args):
    cfg = hy2_config(host)
    if not cfg:
        return []

    port_hopping = cfg.get("portHopping") or {}
    listen = str(cfg.get("listenPort"))
    if port_hopping.get("enable"):
        listen = f"{port_hopping['from']}-{port_hopping['to']}"

    masquerade = ((cfg.get("masquerade") or {}).get("proxy") or {})
    obfs_password_file = cfg.get("obfsPasswordFile")
    entry = {
        "kind": "hy2",
        "name": "hy2",
        "protocol": "hysteria2",
        "address": host_address,
        "port": cfg.get("listenPort"),
        "listen": listen,
        "portHopping": cfg.get("portHopping") or {},
        "passwordSecret": secret_key_from_runtime_path(cfg.get("passwordFile")),
        "tls": {
            "certFile": cfg.get("tls", {}).get("certFile"),
            "keyFile": cfg.get("tls", {}).get("keyFile"),
            "sni": hy2_sni(cfg),
            "insecure": (cfg.get("client") or {}).get("insecure", False),
        },
        "masquerade": {
            "url": masquerade.get("url") or "",
            "rewriteHost": masquerade.get("rewriteHost"),
        },
        "uri": hy2_uri(host, host_address, cfg, secrets, args.name),
    }
    if obfs_password_file:
        entry["obfs"] = {
            "type": "salamander",
            "passwordSecret": secret_key_from_runtime_path(obfs_password_file),
        }
    return [entry]


def print_profile_text(host, address, entries, *, uri_only=False):
    if uri_only:
        for entry in entries:
            if entry.get("uri"):
                print(entry["uri"])
        return

    print(f"Host: {host}")
    print(f"Address: {address}")
    for entry in entries:
        print()
        if entry["kind"] == "xray":
            print(f"[Xray: {entry['name']}]")
            print(f"Protocol: {entry['protocol']}")
            print(f"Address: {entry['address']}")
            print(f"Port: {entry['port']}")
            if entry["protocol"] == "vless":
                print(f"Transport: {entry['transport']}")
                print(f"Security: {entry['security']}")
                print(f"UUID: {entry['uuid']}")
                if entry.get("flow"):
                    print(f"Flow: {entry['flow']}")
                xhttp = entry.get("xhttp")
                if xhttp:
                    print(f"xHTTP path: {xhttp.get('path') or '-'}")
                    print(f"xHTTP mode: {xhttp.get('mode') or '-'}")
                    if xhttp.get("host"):
                        print(f"xHTTP host: {xhttp.get('host')}")
                tls = entry.get("tls")
                if tls:
                    print(f"TLS SNI: {tls.get('sni') or '-'}")
                    if tls.get("alpn"):
                        print(f"TLS ALPN: {', '.join(tls['alpn'])}")
                reality = entry.get("reality")
                if reality:
                    print(f"Reality dest: {reality.get('dest')}")
                    print(f"SNI: {reality.get('sni')}")
                    print(f"Reality public key: {reality.get('publicKey')}")
                    print(f"Short ID: {reality.get('shortId')}")
                    print(f"Fingerprint: {reality.get('fingerprint')}")
            elif entry["protocol"] == "shadowsocks":
                print(f"Method: {entry.get('method')}")
                print(f"Network: {entry.get('network')}")
            if entry.get("uri"):
                print(f"URI: {entry['uri']}")
        elif entry["kind"] == "xray-xhttp-split":
            up = entry["uplink"]
            down = entry["downlink"]
            print(f"[Xray Combined: {entry['name']} ({entry['upName']} + {entry['downName']})]")
            print(f"Uplink: {up['address']}:{up['port']} ({up['security']}, mode={up['mode']})")
            print(f"Downlink: {down['address']}:{down['port']} ({down['security']}, mode={down['mode']})")
            if entry.get("uri"):
                print(f"URI: {entry['uri']}")
        elif entry["kind"] == "sing-box":
            print(f"[sing-box: {entry['name']}]")
            print(f"Protocol: {entry['protocol']}")
            print(f"Address: {entry['address']}")
            print(f"Port: {entry['port']}")
            print(f"Method: {entry.get('method')}")
            print(f"Network: {entry.get('network')}")
            if entry.get("uri"):
                print(f"URI: {entry['uri']}")
        elif entry["kind"] == "wireguard":
            print(f"[WireGuard: {entry['name']}]")
            print(f"Address: {entry['address']}")
            print(f"Interface IPs: {', '.join(entry['ips']) if entry['ips'] else '-'}")
            print(f"Listen port: {entry.get('listenPort') or '-'}")
            if entry.get("mtu"):
                print(f"MTU: {entry['mtu']}")
            print(f"Private key secret: {entry.get('privateKeySecret') or '-'}")
            print(f"Public key: {entry.get('publicKey') or 'unavailable locally'}")
            peers = entry.get("peers") or []
            if peers:
                print("Peers:")
                for peer in peers:
                    print(f"  - Public key: {peer.get('publicKey')}")
                    if peer.get("endpoint"):
                        print(f"    Endpoint: {peer.get('endpoint')}")
                    allowed = peer.get("allowedIPs") or []
                    if allowed:
                        print(f"    Allowed IPs: {', '.join(allowed)}")
                    if peer.get("persistentKeepalive") is not None:
                        print(f"    Persistent keepalive: {peer.get('persistentKeepalive')}")
            else:
                print("Peers: -")
        elif entry["kind"] == "hy2":
            print(f"[HY2: {entry['name']}]")
            print(f"Protocol: {entry['protocol']}")
            print(f"Address: {entry['address']}")
            print(f"Listen: {entry.get('listen') or entry['port']}")
            port_hopping = entry.get("portHopping") or {}
            if port_hopping.get("enable"):
                print(f"Port hopping: {port_hopping.get('from')}-{port_hopping.get('to')}")
                print(f"Hop interval: {port_hopping.get('hopInterval')}")
            print(f"Password secret: {entry.get('passwordSecret') or '-'}")
            tls = entry.get("tls") or {}
            print(f"SNI: {tls.get('sni') or '-'}")
            print(f"TLS insecure: {tls.get('insecure')}")
            print(f"TLS cert file: {tls.get('certFile') or '-'}")
            masquerade = entry.get("masquerade") or {}
            if masquerade.get("url"):
                print(f"Masquerade URL: {masquerade.get('url')}")
                print(f"Masquerade rewrite host: {masquerade.get('rewriteHost')}")
            obfs = entry.get("obfs")
            if obfs:
                print(f"Obfs: {obfs.get('type')}")
                print(f"Obfs password secret: {obfs.get('passwordSecret')}")
            if entry.get("uri"):
                print(f"URI: {entry['uri']}")


def _yaml_scalar(value):
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (int, float)):
        return str(value)
    text = str(value)
    if text == "" or any(ch in text for ch in ':#{}[],&*!|>\'"%@`') or text.strip() != text:
        return json.dumps(text)
    if text.lower() in ("true", "false", "null", "yes", "no", "on", "off"):
        return json.dumps(text)
    return text


def _dump_yaml(value, indent=0):
    pad = " " * indent
    if isinstance(value, dict):
        lines = []
        for k, v in value.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                lines.extend(_dump_yaml(v, indent + 2))
            elif isinstance(v, dict):
                lines.append(f"{pad}{k}: {{}}")
            elif isinstance(v, list):
                lines.append(f"{pad}{k}: []")
            else:
                lines.append(f"{pad}{k}: {_yaml_scalar(v)}")
        return lines
    if isinstance(value, list):
        lines = []
        for item in value:
            if isinstance(item, dict) and item:
                items = list(item.items())
                k0, v0 = items[0]
                if isinstance(v0, (dict, list)) and v0:
                    lines.append(f"{pad}- {k0}:")
                    lines.extend(_dump_yaml(v0, indent + 4))
                else:
                    lines.append(f"{pad}- {k0}: {_yaml_scalar(v0)}")
                for k, v in items[1:]:
                    if isinstance(v, (dict, list)) and v:
                        lines.append(f"{pad}  {k}:")
                        lines.extend(_dump_yaml(v, indent + 4))
                    else:
                        lines.append(f"{pad}  {k}: {_yaml_scalar(v)}")
            else:
                lines.append(f"{pad}- {_yaml_scalar(item)}")
        return lines
    return [f"{pad}{_yaml_scalar(value)}"]


def _mihomo_tls_fields(info, fallback_sni=""):
    out = {}
    if info.get("reality"):
        r = info["reality"]
        out["tls"] = True
        if r.get("sni"):
            out["servername"] = r["sni"]
        out["client-fingerprint"] = r.get("fingerprint") or "chrome"
        ro = {"public-key": r.get("publicKey") or ""}
        if r.get("shortId"):
            ro["short-id"] = r["shortId"]
        out["reality-opts"] = ro
    elif info.get("tls"):
        t = info["tls"]
        out["tls"] = True
        sni = t.get("sni") or fallback_sni
        if sni:
            out["servername"] = sni
        alpn = t.get("alpn") or []
        if alpn:
            out["alpn"] = ["h2"] if "h2" in alpn else alpn
        out["client-fingerprint"] = info.get("fingerprint") or "chrome"
        ech = t.get("ech") or {}
        if ech.get("enable"):
            eo = {"enable": True}
            if ech.get("config"):
                eo["config"] = ech["config"]
            elif ech.get("queryServerName"):
                eo["query-server-name"] = ech["queryServerName"]
            out["ech-opts"] = eo
    return out


def format_mihomo_yaml(host, entries):
    split_entries = [e for e in entries if e["kind"] == "xray-xhttp-split"]
    skip_names = set()
    for s in split_entries:
        skip_names.add(s["upName"])
        skip_names.add(s["downName"])

    proxies = []
    for entry in entries:
        kind = entry["kind"]
        if kind == "xray" and entry["name"] in skip_names:
            continue

        if kind == "xray-xhttp-split":
            up = entry["uplink"]
            down = entry["downlink"]
            reuse = {
                "max-concurrency": "16-32",
                "h-max-reusable-secs": "1800-3000",
                "h-keep-alive-period": 0,
            }
            dl = {
                "server": down["address"],
                "port": down["port"],
                "reuse-settings": reuse,
            }
            if down.get("path"):
                dl["path"] = down["path"]
            if down.get("host"):
                dl["host"] = down["host"]
            dl.update(_mihomo_tls_fields(down, down["address"]))
            if up.get("tls", {}).get("ech", {}).get("enable") and "ech-opts" not in dl:
                dl["ech-opts"] = {"enable": False}

            xhttp_opts = {
                "mode": up["mode"],
                "reuse-settings": reuse,
                "download-settings": dl,
            }
            if up.get("path"):
                xhttp_opts["path"] = up["path"]
            if up.get("host"):
                xhttp_opts["host"] = up["host"]

            node = {
                "name": f"{host}-xhttp-split",
                "type": "vless",
                "server": up["address"],
                "port": up["port"],
                "uuid": entry["uuid"],
                "udp": True,
                "network": "xhttp",
            }
            node.update(_mihomo_tls_fields(up, up["address"]))
            if entry.get("encryption") and entry["encryption"] != "none":
                node["encryption"] = entry["encryption"]
            node["xhttp-opts"] = xhttp_opts
            proxies.append(node)
        elif kind == "xray" and entry["protocol"] == "vless":
            node = {
                "name": f"{host}-{entry['name']}",
                "type": "vless",
                "server": entry["address"],
                "port": entry["port"],
                "uuid": entry["uuid"],
                "udp": True,
                "network": entry["transport"],
            }
            if entry.get("flow"):
                node["flow"] = entry["flow"]
            if entry.get("encryption") and entry["encryption"] != "none":
                node["encryption"] = entry["encryption"]
            node.update(_mihomo_tls_fields(entry, entry["address"]))
            if entry.get("xhttp"):
                xo = {}
                if entry["xhttp"].get("path"):
                    xo["path"] = entry["xhttp"]["path"]
                if entry["xhttp"].get("host"):
                    xo["host"] = entry["xhttp"]["host"]
                if entry["xhttp"].get("mode"):
                    xo["mode"] = entry["xhttp"]["mode"]
                node["xhttp-opts"] = xo
            proxies.append(node)
        elif kind in ("xray", "sing-box") and entry["protocol"] == "shadowsocks":
            uri = entry.get("uri") or ""
            password = ""
            if uri.startswith("ss://") and "@" in uri:
                b64 = uri[5:].split("@", 1)[0]
                b64 += "=" * (-len(b64) % 4)
                decoded = base64.urlsafe_b64decode(b64.encode()).decode()
                if ":" in decoded:
                    password = decoded.split(":", 1)[1]
            proxies.append(
                {
                    "name": f"{host}-{entry['name']}",
                    "type": "ss",
                    "server": entry["address"],
                    "port": entry["port"],
                    "cipher": entry["method"],
                    "password": password,
                    "udp": "udp" in (entry.get("network") or ""),
                }
            )

    return "\n".join(_dump_yaml({"proxies": proxies})) + "\n"


def cmd_profile(args, config):
    address = args.host_address or host_target(args.host)
    secrets = load_host_secrets(args.host, config)
    entries = []
    if args.kind in ("all", "xray"):
        entries.extend(xray_profile_entries(args.host, address, secrets, args))
    if args.kind in ("all", "sing-box"):
        entries.extend(sing_box_profile_entries(args.host, address, secrets, args))
    if args.kind in ("all", "hy2"):
        entries.extend(hy2_profile_entries(args.host, address, secrets, args))
    if args.kind in ("all", "wireguard"):
        entries.extend(wireguard_profile_entries(args.host, address, secrets, args))

    if not entries:
        die(f"host {args.host} has no matching client profiles")

    if args.format == "json":
        print(json.dumps({"host": args.host, "address": address, "profiles": entries}, indent=2) + "\n")
    elif args.format == "mihomo":
        print(format_mihomo_yaml(args.host, entries), end="")
    else:
        print_profile_text(args.host, address, entries, uri_only=getattr(args, "uri_only", False))
