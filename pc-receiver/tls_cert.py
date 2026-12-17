# -*- coding: utf-8 -*-
"""TLS 自签证书管理 + 配对码生成。

证书：首次启动用 cryptography 生成自签证书，存 %LOCALAPPDATA%/ScreenMirror/。
配对码：每次服务启动随机生成 6 位数字，显示在电脑窗口上；
手机端输入同一码值才被允许投屏/控制 —— 防同网未授权设备连接。
"""
import os
import secrets


def cert_dir() -> str:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = os.path.join(base, "ScreenMirror")
    os.makedirs(d, exist_ok=True)
    return d


def get_or_create_cert():
    """返回 (certfile, keyfile) 路径；失败返回 None（TLS 不可用，退回明文）。"""
    cert_path = os.path.join(cert_dir(), "sm-cert.pem")
    key_path = os.path.join(cert_dir(), "sm-key.pem")
    if os.path.exists(cert_path) and os.path.exists(key_path):
        return cert_path, key_path
    try:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
        import datetime
        import ipaddress

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, u"ScreenMirror")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (
            x509.CertificateBuilder()
            .subject_name(name)
            .issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now)
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName(u"localhost"),
                     x509.IPAddress(ipaddress.ip_address(u"127.0.0.1"))]
                ), critical=False)
            .sign(key, hashes.SHA256())
        )
        with open(cert_path, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        with open(key_path, "wb") as f:
            f.write(key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption()))
        return cert_path, key_path
    except ImportError:
        print("[提示] 未安装 cryptography，TLS 加密不可用；pip install cryptography 启用")
        return None
    except Exception as e:
        print("[提示] 生成 TLS 证书失败（%s），退回明文连接" % e)
        return None


def new_pairing_code() -> str:
    """生成 6 位数字配对码（每次启动随机）。"""
    return "%06d" % secrets.randbelow(1_000_000)


def verify_code(code, expect) -> bool:
    """常量时间比较，避免时序侧信道。"""
    if not code or not expect:
        return False
    code = str(code).strip()
    ok = len(code) == len(expect)
    for a, b in zip(code, expect):
        ok &= (a == b)
    return ok and len(expect) > 0
