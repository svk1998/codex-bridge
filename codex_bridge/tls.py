"""TLS helpers: `cbridge-server init-tls`, certificate fingerprints and key ACL checks."""

from __future__ import annotations

import ctypes
import hashlib
import ipaddress
import os
import ssl
import subprocess
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path

CERT_DAYS = 825

# Accounts allowed to hold access to the private key besides the current user.
SYSTEM_SID = "S-1-5-18"
ADMINISTRATORS_SID = "S-1-5-32-544"
# Grants access to whoever owns the file, so it is judged by the owner's SID.
OWNER_RIGHTS_SID = "S-1-3-4"
WELL_KNOWN = {
    "S-1-1-0": "Everyone",
    "S-1-5-11": "Authenticated Users",
    "S-1-5-32-545": "Users",
    "S-1-5-32-546": "Guests",
}


def default_tls_dir() -> Path:
    return Path(os.environ["APPDATA"]) / "codex-bridge" / "tls"


def fingerprint_der(der: bytes) -> str:
    digest = hashlib.sha256(der).hexdigest().upper()
    return ":".join(digest[i:i + 2] for i in range(0, len(digest), 2))


def cert_fingerprint(pem_path: str | Path) -> str:
    """SHA-256 fingerprint of the first certificate in a PEM file."""
    text = Path(pem_path).read_text(encoding="ascii")
    start = text.index("-----BEGIN CERTIFICATE-----")
    end = text.index("-----END CERTIFICATE-----", start) + len("-----END CERTIFICATE-----")
    return fingerprint_der(ssl.PEM_cert_to_DER_cert(text[start:end]))


# --------------------------------------------------------------------------- Windows ACLs

_advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

SE_FILE_OBJECT = 1
OWNER_SECURITY_INFORMATION = 0x1
DACL_SECURITY_INFORMATION = 0x4
TOKEN_QUERY = 0x8
TokenUser = 1
AclSizeInformation = 2
INHERIT_ONLY_ACE = 0x08
ACCESS_ALLOWED_TYPES = {0x0, 0x9}          # ACCESS_ALLOWED_ACE, ACCESS_ALLOWED_CALLBACK_ACE
ACCESS_ALLOWED_OBJECT_TYPES = {0x5, 0xB}   # object ACEs: SID sits at a variable offset


class ACL_SIZE_INFORMATION(ctypes.Structure):
    _fields_ = [("AceCount", wintypes.DWORD), ("AclBytesInUse", wintypes.DWORD),
                ("AclBytesFree", wintypes.DWORD)]


class ACE_HEADER(ctypes.Structure):
    _fields_ = [("AceType", wintypes.BYTE), ("AceFlags", wintypes.BYTE), ("AceSize", wintypes.WORD)]


_PVOID = ctypes.c_void_p
_advapi32.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD,
                                            ctypes.POINTER(_PVOID), ctypes.POINTER(_PVOID),
                                            ctypes.POINTER(_PVOID), ctypes.POINTER(_PVOID),
                                            ctypes.POINTER(_PVOID)]
_advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
_advapi32.GetAclInformation.argtypes = [_PVOID, _PVOID, wintypes.DWORD, ctypes.c_int]
_advapi32.GetAclInformation.restype = wintypes.BOOL
_advapi32.GetAce.argtypes = [_PVOID, wintypes.DWORD, ctypes.POINTER(_PVOID)]
_advapi32.GetAce.restype = wintypes.BOOL
_advapi32.ConvertSidToStringSidW.argtypes = [_PVOID, ctypes.POINTER(wintypes.LPWSTR)]
_advapi32.ConvertSidToStringSidW.restype = wintypes.BOOL
_advapi32.OpenProcessToken.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.POINTER(wintypes.HANDLE)]
_advapi32.OpenProcessToken.restype = wintypes.BOOL
_advapi32.GetTokenInformation.argtypes = [wintypes.HANDLE, ctypes.c_int, _PVOID, wintypes.DWORD,
                                          ctypes.POINTER(wintypes.DWORD)]
_advapi32.GetTokenInformation.restype = wintypes.BOOL
_kernel32.GetCurrentProcess.restype = wintypes.HANDLE
_kernel32.LocalFree.argtypes = [_PVOID]
_kernel32.LocalFree.restype = _PVOID
_kernel32.CloseHandle.argtypes = [wintypes.HANDLE]


def _sid_string(psid: int) -> str:
    out = wintypes.LPWSTR()
    if not _advapi32.ConvertSidToStringSidW(psid, ctypes.byref(out)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        return out.value
    finally:
        _kernel32.LocalFree(ctypes.cast(out, _PVOID))


def current_user_sid() -> str:
    token = wintypes.HANDLE()
    if not _advapi32.OpenProcessToken(_kernel32.GetCurrentProcess(), TOKEN_QUERY, ctypes.byref(token)):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        size = wintypes.DWORD()
        _advapi32.GetTokenInformation(token, TokenUser, None, 0, ctypes.byref(size))
        buf = ctypes.create_string_buffer(size.value)
        if not _advapi32.GetTokenInformation(token, TokenUser, buf, size, ctypes.byref(size)):
            raise ctypes.WinError(ctypes.get_last_error())
        return _sid_string(_PVOID.from_buffer(buf).value)
    finally:
        _kernel32.CloseHandle(token)


def key_acl_problems(path: str | Path) -> list[str]:
    """Accounts other than the current user, SYSTEM and Administrators that the
    file's DACL grants any access to. An empty list means the key is locked down."""
    powner, pdacl, psd = _PVOID(), _PVOID(), _PVOID()
    rc = _advapi32.GetNamedSecurityInfoW(str(path), SE_FILE_OBJECT,
                                         OWNER_SECURITY_INFORMATION | DACL_SECURITY_INFORMATION,
                                         ctypes.byref(powner), None, ctypes.byref(pdacl), None,
                                         ctypes.byref(psd))
    if rc != 0:
        raise ctypes.WinError(rc)
    try:
        if not pdacl.value:
            return ["Everyone (the file has no access list)"]
        info = ACL_SIZE_INFORMATION()
        if not _advapi32.GetAclInformation(pdacl, ctypes.byref(info), ctypes.sizeof(info),
                                           AclSizeInformation):
            raise ctypes.WinError(ctypes.get_last_error())
        allowed = {current_user_sid(), SYSTEM_SID, ADMINISTRATORS_SID}
        owner = _sid_string(powner.value)
        if owner in allowed:
            allowed.add(OWNER_RIGHTS_SID)
        problems = []
        for i in range(info.AceCount):
            pace = _PVOID()
            if not _advapi32.GetAce(pdacl, i, ctypes.byref(pace)):
                raise ctypes.WinError(ctypes.get_last_error())
            header = ACE_HEADER.from_address(pace.value)
            if header.AceFlags & INHERIT_ONLY_ACE:
                continue
            if header.AceType in ACCESS_ALLOWED_TYPES:
                sid = _sid_string(pace.value + 8)  # ACE_HEADER (4) + ACCESS_MASK (4)
                if sid not in allowed:
                    problems.append(WELL_KNOWN.get(sid, sid))
            elif header.AceType in ACCESS_ALLOWED_OBJECT_TYPES:
                problems.append("an object-specific access entry")
        return problems
    finally:
        _kernel32.LocalFree(psd)


def lock_to_current_user(path: str | Path) -> None:
    """Remove inherited access and grant full control to the current user only."""
    sid = current_user_sid()
    p = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"*{sid}:F"],
                       capture_output=True, text=True)
    if p.returncode != 0:
        raise OSError(f"icacls failed: {p.stdout.strip()} {p.stderr.strip()}")


# --------------------------------------------------------------------------- init-tls


def init_tls(ip: str, out_dir: str | Path | None = None) -> tuple[Path, Path, str]:
    """Write a self-signed EC P-256 certificate for `ip` and its locked-down key.

    Returns (cert_path, key_path, sha256_fingerprint).
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

    addr = ipaddress.ip_address(ip)
    out = Path(out_dir) if out_dir else default_tls_dir()
    out.mkdir(parents=True, exist_ok=True)

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"codex-bridge {addr}")])
    now = datetime.now(timezone.utc)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=CERT_DAYS))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(addr)]), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=False,
                                     key_encipherment=False, data_encipherment=False,
                                     key_agreement=False, key_cert_sign=False, crl_sign=False,
                                     encipher_only=False, decipher_only=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(ski, critical=False)
        .add_extension(x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski),
                       critical=False)
        .sign(key, hashes.SHA256())
    )

    cert_path, key_path = out / "cert.pem", out / "key.pem"
    key_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                           serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()))
    lock_to_current_user(key_path)
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    return cert_path, key_path, fingerprint_der(cert.public_bytes(serialization.Encoding.DER))
