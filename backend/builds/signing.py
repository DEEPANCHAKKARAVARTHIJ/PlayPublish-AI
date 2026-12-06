"""Trusted-host keystore operations; secret values stay out of build containers and responses."""

from __future__ import annotations

import csv
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from backend.builds.engine import BuildEngineError, _run_cancellable
from backend.security.signing_secrets import SecretScope, SigningSecretError, resolve

# Only the variables a JDK/SDK tool needs; nothing else from the backend reaches it.
_TOOL_ENVIRONMENT = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "TEMP",
    "TMP",
    "JAVA_HOME",
    "ANDROID_HOME",
    "ANDROID_SDK_ROOT",
)


def reject_symlink_components(path: Path) -> None:
    absolute = Path(os.path.abspath(path))
    cursor = Path(absolute.anchor)
    for component in absolute.parts[1:]:
        cursor = cursor / component
        if cursor.exists() and cursor.is_symlink():
            raise BuildEngineError("signing", "Signing storage path cannot contain symlinks.")


def _windows_tool(name: str) -> str:
    """Resolve a Windows system tool by absolute path so PATH entries cannot shadow it."""
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
    return str(Path(root) / "System32" / name)


def secure_signing_path(path: Path, *, directory: bool = False) -> None:
    """Restrict signing material to the service account and SYSTEM on Windows; use 0700/0600 on POSIX."""
    reject_symlink_components(path)
    try:
        os.chmod(path, 0o700 if directory else 0o600)
    except OSError as exc:
        raise BuildEngineError(
            "signing", "Signing storage permissions could not be restricted."
        ) from exc
    if os.name != "nt":
        return
    try:
        identity = subprocess.run(
            [_windows_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=5,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        rows = list(csv.reader(identity.stdout.splitlines())) if identity.returncode == 0 else []
        sid = rows[0][1] if rows and len(rows[0]) > 1 else ""
        if not re.fullmatch(r"S-1-[0-9-]+", sid):
            raise ValueError("Service account SID is unavailable")
        inherited = "(OI)(CI)F" if directory else "F"
        result = subprocess.run(
            [
                _windows_tool("icacls.exe"),
                str(path),
                "/inheritance:r",
                "/grant:r",
                f"*{sid}:{inherited}",
                f"*S-1-5-18:{inherited}",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        raise BuildEngineError(
            "signing", "Windows signing storage ACLs could not be applied."
        ) from exc
    if result.returncode:
        raise BuildEngineError("signing", "Windows signing storage ACLs could not be applied.")


def signing_environment(store_ref: str, key_ref: str, scope: SecretScope) -> dict[str, str]:
    """Minimal subprocess environment holding only the two bound signing secrets."""
    try:
        store_password = resolve(store_ref, scope)
        key_password = resolve(key_ref, scope)
    except SigningSecretError as exc:
        raise BuildEngineError("signing", str(exc)) from exc
    env = {key: os.environ[key] for key in _TOOL_ENVIRONMENT if key in os.environ}
    env[store_ref] = store_password
    env[key_ref] = key_password
    return env


def inspect_keystore(
    path: Path, alias: str, store_ref: str, key_ref: str, scope: SecretScope
) -> str:
    keytool = shutil.which("keytool")
    if not keytool or not path.is_file() or path.is_symlink():
        raise BuildEngineError("signing", "Keystore or trusted JDK keytool is unavailable.")
    env = signing_environment(store_ref, key_ref, scope)
    try:
        result = subprocess.run(
            [keytool, "-list", "-v", "-keystore", str(path), "-storepass:env", store_ref],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=30,
            check=False,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildEngineError("signing", "Keystore verification failed.") from exc
    output = result.stdout
    aliases = re.findall(r"(?im)^Alias name:\s*(.*?)\s*$", output)
    if result.returncode or alias not in aliases:
        raise BuildEngineError(
            "signing", "Keystore password is incorrect or the requested alias is absent."
        )
    alias_start = re.search(rf"(?im)^Alias name:\s*{re.escape(alias)}\s*$", output)
    if not alias_start:
        raise BuildEngineError("signing", "Requested keystore alias could not be inspected.")
    following = re.search(r"(?im)^Alias name:", output[alias_start.end() :])
    alias_output = (
        output[alias_start.start() : alias_start.end() + following.start()]
        if following
        else output[alias_start.start() :]
    )
    match = re.search(r"(?im)^\s*SHA256:\s*((?:[0-9A-F]{2}:?){32})\s*$", alias_output)
    if not match:
        raise BuildEngineError("signing", "Keystore certificate fingerprint could not be verified.")
    with tempfile.TemporaryDirectory(prefix="playpublish-keystore-check-") as temporary:
        csr = Path(temporary) / "alias-check.csr"
        try:
            private_key_check = subprocess.run(
                [
                    keytool,
                    "-certreq",
                    "-keystore",
                    str(path),
                    "-alias",
                    alias,
                    "-storepass:env",
                    store_ref,
                    "-keypass:env",
                    key_ref,
                    "-file",
                    str(csr),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=30,
                check=False,
                env=env,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise BuildEngineError("signing", "Keystore key password verification failed.") from exc
        if private_key_check.returncode or not csr.is_file():
            raise BuildEngineError(
                "signing", "Keystore key password is incorrect for the requested alias."
            )
    return match.group(1).replace(":", "").lower()


def sign_artifact(path: Path, artifact_type: str, profile: dict, should_stop=None) -> None:
    keystore = Path(profile["keystore_path"]).expanduser()
    if keystore.is_symlink():
        raise BuildEngineError("signing", "Signing keystore cannot be a symlink.")
    keystore = keystore.resolve(strict=True)
    root = Path(profile.get("keystore_root", keystore.parent)).expanduser().resolve()
    try:
        keystore.relative_to(root)
    except ValueError as exc:
        raise BuildEngineError(
            "signing", "Signing keystore escaped the configured profile directory."
        ) from exc
    alias = profile["key_alias"]
    store_ref, key_ref = profile["store_password_env"], profile["key_password_env"]
    scope = SecretScope(profile["application_id"], profile.get("package_name"))
    if (
        inspect_keystore(keystore, alias, store_ref, key_ref, scope)
        != profile["certificate_sha256"]
    ):
        raise BuildEngineError(
            "signing", "Keystore certificate changed after profile verification."
        )
    env = signing_environment(store_ref, key_ref, scope)
    output = path.with_name(path.stem + "-signed" + path.suffix)
    if artifact_type == "aab":
        executable = shutil.which("jarsigner")
        command = [
            executable or "jarsigner",
            "-keystore",
            str(keystore),
            "-storepass:env",
            store_ref,
            "-keypass:env",
            key_ref,
            "-signedjar",
            str(output),
            str(path),
            alias,
        ]
    elif artifact_type == "apk":
        sdk = os.environ.get("ANDROID_SDK_ROOT") or os.environ.get("ANDROID_HOME")
        tools = (
            (
                list((Path(sdk) / "build-tools").glob("*/apksigner.bat"))
                + list((Path(sdk) / "build-tools").glob("*/apksigner"))
            )
            if sdk
            else []
        )
        signer = next(
            (candidate for candidate in sorted(tools, reverse=True) if candidate.is_file()), None
        )
        command = [
            str(signer or "apksigner"),
            "sign",
            "--ks",
            str(keystore),
            "--ks-key-alias",
            alias,
            "--ks-pass",
            f"env:{store_ref}",
            "--key-pass",
            f"env:{key_ref}",
            "--out",
            str(output),
            str(path),
        ]
    else:
        raise BuildEngineError("signing", "Unsupported artifact type for signing.")
    try:
        result_code, _ = _run_cancellable(
            command,
            timeout=60,
            env=env,
            should_stop=should_stop or (lambda: None),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        output.unlink(missing_ok=True)
        raise BuildEngineError("signing", "Trusted signing tool could not complete.") from exc
    if result_code or not output.is_file():
        output.unlink(missing_ok=True)
        raise BuildEngineError(
            "signing", "Signing failed; verify the profile credentials and alias."
        )
    path.unlink(missing_ok=True)
    output.replace(path)


def generate_keystore(
    path: Path, alias: str, store_ref: str, key_ref: str, scope: SecretScope
) -> str:
    keytool = shutil.which("keytool")
    if not keytool:
        raise BuildEngineError("signing", "A trusted JDK keytool is required for key generation.")
    env = signing_environment(store_ref, key_ref, scope)
    try:
        result = subprocess.run(
            [
                keytool,
                "-genkeypair",
                "-keystore",
                str(path),
                "-storetype",
                "JKS",
                "-alias",
                alias,
                "-keyalg",
                "RSA",
                "-keysize",
                "3072",
                "-validity",
                "10000",
                "-dname",
                "CN=PlayPublish Upload Key",
                "-storepass:env",
                store_ref,
                "-keypass:env",
                key_ref,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=60,
            check=False,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise BuildEngineError("signing", "Key generation failed.") from exc
    if result.returncode or not path.is_file():
        raise BuildEngineError(
            "signing", "Key generation failed; check approved secret references."
        )
    return inspect_keystore(path, alias, store_ref, key_ref, scope)
