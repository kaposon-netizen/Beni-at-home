"""TLS LAN gateway: paired remote routes only, never parent/memory APIs."""
import os
import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import logging
from pathlib import Path
import re
import ssl
import sys
import subprocess
import tempfile
from urllib.request import HTTPSHandler, ProxyHandler, build_opener

import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

ROOT=Path(__file__).resolve().parent
LOG=logging.getLogger(__name__)
HOME_NETWORKS = tuple(map(ipaddress.IPv4Network, ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")))
ROUTES={"pair","state","frame","command","voice/start","voice/pcm","voice/stop","voice/ask",
        "practice/latest","practice/start","practice/finish","practice/cancel","practice/delete","practice/speak"}


def replace_file(path, content):
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as staged:
        temporary = Path(staged.name)
        try:
            staged.write(content)
            staged.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def local_hostname():
    name = subprocess.check_output(["/usr/sbin/scutil", "--get", "LocalHostName"], text=True).strip().lower()
    return name + ".local"


def gateway_identity(host):
    if re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.local", host):
        return x509.DNSName(host)
    address = ipaddress.IPv4Address(host)
    if not address.is_private or address.is_loopback or address.is_unspecified or address.is_link_local:
        raise ValueError("Expected a home LAN IPv4 address or the Mac Bonjour hostname")
    return x509.IPAddress(address)


def configure(host, root=ROOT, *, migrate=False):
    identity = gateway_identity(host)
    root=Path(root)
    data=root/"data"
    data.mkdir(parents=True,exist_ok=True,mode=0o700)
    key_path,cert_path=data/"gateway-key.pem",data/"gateway-cert.pem"
    now=datetime.now(timezone.utc)
    cert=None
    if cert_path.exists():
        cert=x509.load_pem_x509_certificate(cert_path.read_bytes())
        sans=cert.extensions.get_extension_for_class(x509.SubjectAlternativeName).value
        if identity not in sans and not migrate:
            raise ValueError("Mac 地址已变化；先保留旧证书，再重新配置并更新遥控 App")
        if not key_path.is_file():
            raise ValueError("家庭网关证书缺少对应私钥，请恢复原私钥")
    if key_path.is_file():
        key=serialization.load_pem_private_key(key_path.read_bytes(),password=None)
        if cert and key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo) != \
                cert.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo):
            raise ValueError("家庭网关证书和私钥不匹配，请恢复原私钥")
    else:
        key=ec.generate_private_key(ec.SECP256R1())
        replace_file(key_path,key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption()))
    if cert is None or cert.not_valid_after_utc <= now or identity not in sans:
        name=x509.Name([x509.NameAttribute(NameOID.COMMON_NAME,"Beni Household Gateway")])
        cert=(x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now-timedelta(minutes=5))
            .not_valid_after(now+timedelta(days=365))
            .add_extension(x509.SubjectAlternativeName([identity]),critical=False)
            .sign(key,hashes.SHA256()))
        replace_file(cert_path,cert.public_bytes(serialization.Encoding.PEM))
    fingerprint=hashlib.sha256(cert.public_bytes(serialization.Encoding.DER)).hexdigest()
    # The Bonjour listener can start alongside a running legacy IP-bound gateway.
    port = 8773 if isinstance(identity, x509.DNSName) else 8771
    config={"host":host,"port":port,"url":f"https://{host}:{port}","certificate_sha256":fingerprint}
    replace_file(data/"gateway.json",(json.dumps(config,indent=2)+"\n").encode())
    java=root/"xfj/src/org/beni/home/remote/BuildConfig.java"
    java.parent.mkdir(parents=True,exist_ok=True)
    replace_file(java,('package org.beni.home.remote;\npublic final class BuildConfig {\n'
        +f'  public static final String SERVER_URL="{config["url"]}";\n'
        +f'  public static final String CERT_SHA256="{fingerprint}";\n'+'}\n').encode())
    return config


def create_gateway(root=ROOT):
    @web.middleware
    async def lan_only(request, handler):
        try:
            peer = ipaddress.IPv4Address(request.remote or "")
        except ValueError:
            raise web.HTTPForbidden()
        if not (peer.is_loopback or any(peer in network for network in HOME_NETWORKS)):
            raise web.HTTPForbidden()
        return await handler(request)

    app=web.Application(client_max_size=1024*1024, middlewares=[lan_only])
    token_path=Path(root)/"data/bridge-token"
    observed_state_statuses=set()

    async def health(request):
        return web.json_response({"service":"Beni paired remote gateway","parent_api_exposed":False})

    async def proxy(request):
        suffix=request.match_info["path"]
        video = re.fullmatch(r"practice/video/[0-9a-f]{32}", suffix)
        evidence = re.fullmatch(r"hunt/evidence/[0-9a-f]{24}", suffix)
        if suffix not in ROUTES and suffix != "hunt/confirm" and not video and not evidence:
            raise web.HTTPNotFound()
        if "Origin" in request.headers or "Sec-Fetch-Site" in request.headers:
            raise web.HTTPForbidden()
        methods=("GET",) if evidence or video or suffix in ("state","frame","practice/latest") else ("POST",)
        if request.method not in methods:
            raise web.HTTPMethodNotAllowed(request.method,list(methods))
        headers={"Authorization":request.headers.get("Authorization",""),
                 "Content-Type":request.headers.get("Content-Type","application/json")}
        if suffix=="pair":
            try:
                peer=ipaddress.IPv4Address(request.remote)
            except (TypeError,ValueError):
                raise web.HTTPForbidden()
            if not peer.is_private or peer.is_loopback or peer.is_unspecified or peer.is_link_local or peer.is_multicast:
                raise web.HTTPForbidden()
            try:
                auth=token_path.read_text().strip()
            except OSError:
                raise web.HTTPServiceUnavailable(text="家庭服务正在启动")
            if not auth:
                raise web.HTTPServiceUnavailable(text="家庭服务正在启动")
            headers.update({"X-Beni-Gateway-Peer":str(peer),"X-Beni-Gateway-Auth":auth})
        try:
            async with aiohttp.ClientSession(trust_env=False) as client:
                async with client.request(request.method,f"http://127.0.0.1:{int(os.environ.get('BENI_FAMILY_PORT', '8770'))}/api/remote/"+suffix,
                    data=await request.read(),headers=headers,
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=60 if suffix in ("voice/ask","practice/speak") else 35 if video or suffix in ("practice/start","practice/finish") else 10)) as response:
                    if 300 <= response.status < 400:
                        raise web.HTTPBadGateway()
                    if suffix == "state" and response.status not in observed_state_statuses:
                        observed_state_statuses.add(response.status)
                        LOG.info("小方机状态请求收到家庭服务回执 HTTP %d", response.status)
                    if video and response.status==200:
                        stream=web.StreamResponse(headers={"Content-Type":"video/mp4","Cache-Control":"no-store",
                                                           "X-Content-Type-Options":"nosniff"})
                        await stream.prepare(request)
                        async for chunk in response.content.iter_chunked(65536):
                            await stream.write(chunk)
                        return stream
                    return web.Response(body=await response.read(),status=response.status,
                        headers={"Content-Type":response.headers.get("Content-Type","application/json"),"Cache-Control":"no-store"})
        except (aiohttp.ClientError, TimeoutError):
            return web.json_response({"error": "家庭服务暂不可用，请稍后重试"}, status=503)

    app.router.add_get("/health",health)
    app.router.add_route("*","/api/remote/{path:.*}",proxy)
    return app


def gateway_ready(root=ROOT):
    data=Path(root)/"data"
    config=json.loads((data/"gateway.json").read_text())
    host=gateway_identity(config["host"]).value
    context=ssl.create_default_context(cafile=str(data/"gateway-cert.pem"))
    client=build_opener(ProxyHandler({}),HTTPSHandler(context=context))
    with client.open(f"https://{host}:{int(config['port'])}/health",timeout=1) as response:
        return response.status == 200 and json.load(response).get("service") == "Beni paired remote gateway"


if __name__=="__main__":
    parser=argparse.ArgumentParser()
    options=parser.add_mutually_exclusive_group()
    options.add_argument("--configure",metavar="LAN_IP")
    options.add_argument("--configure-local", action="store_true", help="Use the Mac Bonjour hostname across DHCP changes")
    options.add_argument("--check",action="store_true",help="核对已配置家庭网关的 HTTPS 健康状态")
    args=parser.parse_args()
    if args.check:
        try:
            sys.exit(0 if gateway_ready() else 1)
        except (OSError,KeyError,TypeError,ValueError):
            sys.exit(1)
    elif args.configure or args.configure_local:
        result=configure(local_hostname() if args.configure_local else args.configure, migrate=args.configure_local)
        print(json.dumps({"configured":True,"url":result["url"],"robot_connected":False},ensure_ascii=False))
        print("网关指纹已写入小方机配置。若证书已轮换，请重启网关并更新小方机应用，已有配对令牌保留。",file=sys.stderr)
    else:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
        config=json.loads((ROOT/"data/gateway.json").read_text())
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version=ssl.TLSVersion.TLSv1_2
        context.load_cert_chain(ROOT/"data/gateway-cert.pem",ROOT/"data/gateway-key.pem")
        web.run_app(create_gateway(),host=("0.0.0.0" if isinstance(gateway_identity(config["host"]), x509.DNSName) else config["host"]),port=config["port"],ssl_context=context,access_log=None)
