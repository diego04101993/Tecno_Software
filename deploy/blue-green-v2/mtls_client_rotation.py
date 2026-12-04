"""Issue and rotate a Caddy upstream client credential without changing routing JSON."""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
from uuid import uuid4


class RotationError(RuntimeError):
    """A stable error code suitable for a private operator log or alert."""


def _require(condition, reason):
    if not condition:
        raise RotationError(reason)


def _openssl(*args, cwd=None, rejection_code="OPENSSL_REJECTED_CREDENTIAL"):
    try:
        result = subprocess.run(
            ["/usr/bin/openssl", *map(str, args)],
            cwd=cwd, env={"LANG": "C", "LC_ALL": "C"},
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            umask=0o077, timeout=20, check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise RotationError("OPENSSL_UNAVAILABLE") from exc
    _require(result.returncode == 0, rejection_code)
    return result.stdout


def _version(name):
    _require(isinstance(name, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", name)
             and name != "current", "INVALID_CREDENTIAL_VERSION")
    return name


def _name(value):
    _require(isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9 .-]{0,62}[A-Za-z0-9.])?", value),
             "INVALID_CLIENT_COMMON_NAME")
    return value


def _private_directory(path):
    path = Path(path).absolute()
    info = path.lstat()
    _require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid()
             and stat.S_IMODE(info.st_mode) == 0o700 and path.resolve() == path,
             "UNSAFE_CREDENTIAL_DIRECTORY")
    return path


def _private_key(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
             and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
             "UNSAFE_CLIENT_KEY")


def _certificate_file(path):
    info = path.lstat()
    _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
             and not info.st_mode & 0o022 and path.resolve() == path, "UNSAFE_CERTIFICATE_FILE")


def _sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _expiry(path):
    raw = _openssl("x509", "-in", path, "-noout", "-enddate", "-dateopt", "iso_8601")
    value = raw.decode("ascii").strip().removeprefix("notAfter=")
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise RotationError("INVALID_CERTIFICATE_EXPIRY") from exc


def _credential(cert, key, trusted_ca, common_name, minimum_remaining_seconds):
    _certificate_file(cert)
    _certificate_file(trusted_ca)
    _private_key(key)
    _openssl("verify", "-x509_strict", "-purpose", "sslclient", "-trusted", trusted_ca, cert,
             rejection_code="CLIENT_CHAIN_OR_VALIDITY_REJECTED")
    cert_pub = _openssl("x509", "-in", cert, "-noout", "-pubkey")
    key_pub = _openssl("pkey", "-in", key, "-pubout")
    _require(cert_pub == key_pub, "CLIENT_CERTIFICATE_KEY_MISMATCH")
    subject = _openssl("x509", "-in", cert, "-noout", "-subject", "-nameopt", "RFC2253").strip()
    _require(subject == f"subject=CN={_name(common_name)}".encode(), "CLIENT_SUBJECT_MISMATCH")
    usage = _openssl("x509", "-in", cert, "-noout", "-ext", "extendedKeyUsage").decode("ascii").splitlines()
    _require(usage and usage[-1].strip() == "TLS Web Client Authentication",
             "CLIENT_EXTENDED_KEY_USAGE")
    _openssl("x509", "-in", cert, "-noout", "-checkend", str(minimum_remaining_seconds),
             rejection_code="CLIENT_CERTIFICATE_EXPIRES_TOO_SOON")
    serial = _openssl("x509", "-in", cert, "-noout", "-serial").decode("ascii").strip()
    _require(re.fullmatch(r"serial=[0-9A-Fa-f]{2,40}", serial), "INVALID_CLIENT_SERIAL")
    expiry, issuer_expiry = _expiry(cert), _expiry(trusted_ca)
    _require(issuer_expiry >= expiry, "CLIENT_ISSUER_EXPIRES_BEFORE_LEAF")
    return {"serial": serial.split("=")[1].lower(), "not_after": expiry.isoformat(),
            "issuer_not_after": issuer_expiry.isoformat()}


def inspect_credential(root, trusted_ca, version, *, common_name, minimum_remaining_seconds=1):
    """Check the chain, intended identity, purpose, key and minimum remaining life."""
    try:
        _require(type(minimum_remaining_seconds) is int and minimum_remaining_seconds >= 0,
                 "INVALID_MINIMUM_LIFETIME")
        base = _private_directory(_private_directory(root) / _version(version))
        return _credential(base / "client.pem", base / "client.key", Path(trusted_ca).absolute(),
                           common_name, minimum_remaining_seconds)
    except (OSError, UnicodeError) as exc:
        raise RotationError("CREDENTIAL_READ_FAILED") from exc


_CA_CONFIG = """\
[ca]
default_ca = issuer
[issuer]
database = index.txt
serial = serial
new_certs_dir = .
default_md = sha256
policy = leaf_policy
[leaf_policy]
commonName = supplied
[client]
basicConstraints = critical,CA:FALSE
keyUsage = critical,digitalSignature
extendedKeyUsage = clientAuth
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid:always
"""


def issue(issuer_cert, issuer_key, version_dir, *, common_name, lifetime_seconds):
    """Sign a client-only certificate with the private issuer kept outside the listener mount."""
    try:
        _require(type(lifetime_seconds) is int and 10 <= lifetime_seconds <= 30 * 86400,
                 "INVALID_CLIENT_CERTIFICATE_LIFETIME")
        target = Path(version_dir).absolute()
        root = _private_directory(target.parent)
        _version(target.name)
        issuer_key = Path(issuer_key).absolute()
        issuer_cert = Path(issuer_cert).absolute()
        _private_key(issuer_key)
        _certificate_file(issuer_cert)
        _require(root not in issuer_key.resolve().parents, "ISSUER_KEY_IN_LISTENER_MOUNT")
        _openssl("x509", "-in", issuer_cert, "-noout", "-checkend", str(lifetime_seconds + 30),
                 rejection_code="CLIENT_ISSUER_EXPIRES_TOO_SOON")
        target.mkdir(mode=0o700, exist_ok=False)
        with tempfile.TemporaryDirectory(prefix=".issue-", dir=root) as temporary:
            stage = Path(temporary)
            (stage / "ca.cnf").write_text(_CA_CONFIG, encoding="ascii")
            (stage / "index.txt").touch()
            (stage / "serial").write_text("01\n", encoding="ascii")
            _openssl("req", "-new", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
                     "-nodes", "-subj", "/CN=" + _name(common_name),
                     "-keyout", stage / "client.key", "-out", stage / "client.csr")
            now = datetime.now(timezone.utc)
            valid_from = (now - timedelta(seconds=5)).strftime("%Y%m%d%H%M%SZ")
            valid_until = (now + timedelta(seconds=lifetime_seconds)).strftime("%Y%m%d%H%M%SZ")
            _openssl("ca", "-batch", "-config", "ca.cnf", "-extensions", "client", "-rand_serial",
                     "-startdate", valid_from, "-enddate", valid_until, "-cert", issuer_cert,
                     "-keyfile", issuer_key, "-in", "client.csr", "-out", "client.pem", "-notext",
                     cwd=stage)
            metadata = _credential(stage / "client.pem", stage / "client.key", issuer_cert, common_name, 1)
            for name in ("client.pem", "client.key"):
                source = stage / name
                with source.open("rb") as handle:
                    os.fsync(handle.fileno())
                os.replace(source, target / name)
            _sync_dir(target)
            _sync_dir(root)
        return metadata["serial"]
    except OSError as exc:
        raise RotationError("CLIENT_ISSUANCE_IO_FAILED") from exc


@contextmanager
def _lock(root):
    fd = os.open(root / ".rotation.lock", os.O_RDONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        _require(stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid()
                 and stat.S_IMODE(info.st_mode) == 0o600 and info.st_nlink == 1,
                 "UNSAFE_CLIENT_ROTATION_LOCK")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RotationError("CLIENT_ROTATION_ALREADY_RUNNING") from exc
        yield
    finally:
        os.close(fd)


def _current(root):
    for name in ("client.pem", "client.key"):
        _require(os.readlink(root / name) == "current/" + name, "CLIENT_LINK_LAYOUT_DRIFT")
    return _version(os.readlink(root / "current"))


def _select(root, version):
    temporary = root / (".current-" + uuid4().hex)
    os.symlink(version, temporary)
    try:
        os.replace(temporary, root / "current")
        _sync_dir(root)
    finally:
        temporary.unlink(missing_ok=True)


def active_status(root, trusted_ca, common_name, renew_before_seconds):
    """Read the selected pair and earliest expiry, including the issuer, without changing it."""
    try:
        _require(type(renew_before_seconds) is int and renew_before_seconds > 0,
                 "INVALID_RENEWAL_LEAD_TIME")
        root = _private_directory(root)
        version = _current(root)
        info = inspect_credential(root, trusted_ca, version, common_name=common_name,
                                  minimum_remaining_seconds=0)
        _require(_current(root) == version, "CLIENT_SELECTION_CHANGED_DURING_READ")
        earliest = min(datetime.fromisoformat(info[k]) for k in ("not_after", "issuer_not_after"))
        remaining = int((earliest - datetime.now(timezone.utc)).total_seconds())
        _require(remaining > 0, "CLIENT_CREDENTIAL_EXPIRED")
        return {"status": "RENEWAL_DUE" if remaining <= renew_before_seconds else "VALID",
                "version": version, "seconds_remaining": remaining, **info}
    except OSError as exc:
        raise RotationError("CLIENT_STATUS_IO_FAILED") from exc


def initialize(root, trusted_ca, version, *, common_name, minimum_remaining_seconds=60):
    """Initialize an unused mount before starting the private or final listener."""
    try:
        root = _private_directory(root)
        with _lock(root):
            _require(not any(os.path.lexists(root / n) for n in ("current", "client.pem", "client.key")),
                     "CLIENT_LAYOUT_ALREADY_INITIALIZED")
            candidate = inspect_credential(root, trusted_ca, version, common_name=common_name,
                                           minimum_remaining_seconds=minimum_remaining_seconds)
            for name in ("client.pem", "client.key"):
                os.symlink("current/" + name, root / name)
            _select(root, version)
            _require(_current(root) == version, "CLIENT_SELECTION_DRIFT")
            return candidate
    except OSError as exc:
        raise RotationError("CLIENT_LAYOUT_INITIALIZATION_FAILED") from exc


def rotate(root, trusted_ca, version, *, common_name, signal, verify, minimum_remaining_seconds=60,
           minimum_rollback_seconds=5):
    """Select a new pair, request reload and attest the newly loaded serial on both paths."""
    try:
        root = _private_directory(root)
        with _lock(root):
            previous = _current(root)
            _require(previous != _version(version), "CLIENT_VERSION_ALREADY_SELECTED")
            old = inspect_credential(root, trusted_ca, previous, common_name=common_name,
                                     minimum_remaining_seconds=minimum_rollback_seconds)
            new = inspect_credential(root, trusted_ca, version, common_name=common_name,
                                     minimum_remaining_seconds=minimum_remaining_seconds)
            _require(old["serial"] != new["serial"], "CLIENT_SERIAL_ALREADY_ACTIVE")
            try:
                _select(root, version)
                signal()
                _require(verify(new["serial"]) is True, "CLIENT_ACTIVATION_NOT_ATTESTED")
            except Exception as activation_error:
                try:
                    chosen = _current(root)
                    _require(chosen in (previous, version), "CLIENT_SELECTION_DRIFT")
                    inspect_credential(root, trusted_ca, previous, common_name=common_name)
                    _select(root, previous)
                    signal()
                    _require(verify(old["serial"]) is True, "CLIENT_ROLLBACK_NOT_ATTESTED")
                except Exception as rollback_error:
                    raise RotationError("CLIENT_ROTATION_AND_ROLLBACK_UNVERIFIED") from rollback_error
                raise RotationError("CLIENT_ROTATION_FAILED_PREVIOUS_RESTORED") from activation_error
            return {"result": "PASS", "previous_serial": old["serial"],
                    "active_serial": new["serial"], "not_after": new["not_after"],
                    "issuer_not_after": new["issuer_not_after"]}
    except OSError as exc:
        raise RotationError("CLIENT_ROTATION_IO_FAILED") from exc
