"""In-process macOS Security.framework Keychain adapter for 256-bit keys.

One generic-password item per (service, account) in the explicit login keychain:
- Single in-process Security.framework calls via stdlib `ctypes` (no `/usr/bin/security`
  subprocess, no lock pre-check TOCTOU window, zero extra dependencies).
- Serialized under a module lock with `SecKeychainSetUserInteractionAllowed(False)`
  enforced and verified via `SecKeychainGetUserInteractionAllowed` for the entire call.
- Explicit keychain handle via `SecKeychainOpen` (never default search list).
- All-applications decrypt ACL (`applicationList = NULL`) justified by the accepted
  same-user threat model so Python interpreter upgrades continue unattended, while
  keeping `change_acl` at zero trusted applications.
- Atomic duplicate refusal (`errSecDuplicateItem == -25299`), raw 32-byte OS CSPRNG
  key storage, metadata-only presence checks (`passwordData = NULL`), and fixed
  content-free status enums.
"""

from __future__ import annotations

import ctypes
import sys
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, Protocol

MASTER_KEY_BYTES = 32

KeyStatus = Literal[
    "ok",
    "key_missing",
    "keychain_locked",
    "keychain_auth_failed",
    "keychain_missing",
    "keychain_error",
    "key_unavailable",
]
KeyPresenceStatus = Literal[
    "present",
    "key_missing",
    "keychain_missing",
    "keychain_error",
    "key_unavailable",
]
KeyWriteStatus = Literal[
    "ok",
    "already_exists",
    "keychain_locked",
    "keychain_auth_failed",
    "keychain_missing",
    "keychain_error",
    "key_unavailable",
]

KEY_STATUSES: frozenset[str] = frozenset(
    {
        "ok",
        "key_missing",
        "keychain_locked",
        "keychain_auth_failed",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
    }
)
KEY_PRESENCE_STATUSES: frozenset[str] = frozenset(
    {
        "present",
        "key_missing",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
    }
)
KEY_WRITE_STATUSES: frozenset[str] = frozenset(
    {
        "ok",
        "already_exists",
        "keychain_locked",
        "keychain_auth_failed",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
    }
)
UNAVAILABLE_KEY_STATUSES: frozenset[str] = frozenset(
    {
        "keychain_locked",
        "keychain_auth_failed",
        "keychain_missing",
        "keychain_error",
        "key_unavailable",
    }
)


def validate_master_key(master_key: bytes) -> bytes:
    if type(master_key) is not bytes or len(master_key) != MASTER_KEY_BYTES:
        raise ValueError(f"master key must be exactly {MASTER_KEY_BYTES} raw bytes")
    return master_key


class KeyLoadResult:
    """Result of loading a 256-bit key; never exposes key bytes in repr/str."""

    __slots__ = ("_master_key", "status")

    def __init__(self, status: KeyStatus, master_key: bytes | None = None) -> None:
        if status not in KEY_STATUSES:
            raise ValueError(f"unknown key status: {status!r}")
        if status == "ok":
            if master_key is None:
                raise ValueError("status 'ok' requires a 32-byte master key")
            validate_master_key(master_key)
        elif master_key is not None:
            raise ValueError("non-'ok' key status must not carry key material")
        self.status: KeyStatus = status
        self._master_key: bytes | None = master_key

    @property
    def master_key(self) -> bytes | None:
        return self._master_key

    def __repr__(self) -> str:
        return f"KeyLoadResult(status={self.status!r})"

    __str__ = __repr__


class KeyAdapter(Protocol):
    """Read-only 256-bit key source."""

    def load_master_key(self) -> KeyLoadResult: ...


class KeyLifecycleAdapter(KeyAdapter, Protocol):
    """Master-key adapter supporting presence checks and non-overwriting writes."""

    def check_presence(self) -> KeyPresenceStatus: ...

    def store_master_key(self, master_key: bytes) -> KeyWriteStatus: ...


class UnsupportedPlatformKeyAdapter:
    """Fail-closed production adapter on non-Darwin platforms (never exposes keys)."""

    def load_master_key(self) -> KeyLoadResult:
        return KeyLoadResult("key_unavailable")

    def check_presence(self) -> KeyPresenceStatus:
        return "key_unavailable"

    def store_master_key(self, master_key: bytes) -> KeyWriteStatus:
        validate_master_key(master_key)
        return "key_unavailable"

    def __repr__(self) -> str:
        return "UnsupportedPlatformKeyAdapter()"

    __str__ = __repr__


# SecKeychainStatus bit flag (Security/SecKeychain.h)
K_SEC_UNLOCK_STATE_STATUS = 1 << 0
K_CF_STRING_ENCODING_UTF8 = 0x08000100

# Exact OSStatus codes (Security/SecBase.h)
ERR_SEC_SUCCESS = 0
ERR_SEC_AUTH_FAILED = -25293
ERR_SEC_NO_SUCH_KEYCHAIN = -25294
ERR_SEC_DUPLICATE_ITEM = -25299
ERR_SEC_ITEM_NOT_FOUND = -25300
ERR_SEC_INTERACTION_NOT_ALLOWED = -25308

_SECURITY_LOCK = threading.Lock()
_CACHED_DARWIN_BINDINGS: _DarwinSecurityBindings | None = None


def default_login_keychain_path() -> Path:
    """Return the explicit path to the current user's macOS login Keychain."""
    return Path.home() / "Library" / "Keychains" / "login.keychain-db"


def _fourcc(code: str) -> int:
    raw = code.encode("ascii")
    return (raw[0] << 24) | (raw[1] << 16) | (raw[2] << 8) | raw[3]


_FOURCC_GENP = _fourcc("genp")
_FOURCC_SVCE = _fourcc("svce")
_FOURCC_ACCT = _fourcc("acct")
_FOURCC_LABL = _fourcc("labl")


class _SecKeychainAttribute(ctypes.Structure):
    _fields_ = [
        ("tag", ctypes.c_uint32),
        ("length", ctypes.c_uint32),
        ("data", ctypes.c_void_p),
    ]


class _SecKeychainAttributeList(ctypes.Structure):
    _fields_ = [
        ("count", ctypes.c_uint32),
        ("attr", ctypes.POINTER(_SecKeychainAttribute)),
    ]


class _SecurityBindings(Protocol):
    """Thin boundary around macOS Security.framework + CoreFoundation calls."""

    def set_user_interaction_allowed(self, allowed: bool) -> int: ...

    def get_user_interaction_allowed(self) -> tuple[int, bool]: ...

    def open_keychain(self, path_utf8: bytes) -> tuple[int, int]: ...

    def get_status(self, kc_handle: int) -> tuple[int, int]: ...

    def find_generic_password(
        self,
        kc_handle: int,
        service: bytes,
        account: bytes,
        *,
        fetch_secret: bool,
    ) -> tuple[int, bytes | None]: ...

    def create_access_with_empty_acl(self, description: bytes) -> tuple[int, int]: ...

    def copy_matching_acl_list(self, access_handle: int, authorization: str) -> int: ...

    def acl_list_count(self, acls_handle: int) -> int: ...

    def acl_list_get(self, acls_handle: int, index: int) -> int: ...

    def acl_set_all_applications(self, acl_handle: int, description: bytes) -> int: ...

    def create_generic_password(
        self,
        kc_handle: int,
        service: bytes,
        account: bytes,
        secret: bytes,
        access_handle: int,
    ) -> int: ...

    def release(self, handle: int) -> None: ...


class _DarwinSecurityBindings:
    """Lazy-loaded stdlib ctypes bindings for macOS Security and CoreFoundation."""

    def __init__(self) -> None:
        sec = ctypes.CDLL("/System/Library/Frameworks/Security.framework/Security")
        cf = ctypes.CDLL(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        self._configure_cf(cf)
        self._configure_security(sec)
        self._sec = sec
        self._cf = cf
        self._k_cf_type_array_callbacks = ctypes.addressof(
            ctypes.c_byte.in_dll(cf, "kCFTypeArrayCallBacks")
        )
        self._k_sec_acl_auth_decrypt = ctypes.c_void_p.in_dll(
            sec, "kSecACLAuthorizationDecrypt"
        )

    @staticmethod
    def _configure_cf(cf: ctypes.CDLL) -> None:
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        cf.CFRelease.restype = None
        cf.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFArrayCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.c_long,
            ctypes.c_void_p,
        ]
        cf.CFArrayCreate.restype = ctypes.c_void_p
        cf.CFArrayGetCount.argtypes = [ctypes.c_void_p]
        cf.CFArrayGetCount.restype = ctypes.c_long
        cf.CFArrayGetValueAtIndex.argtypes = [ctypes.c_void_p, ctypes.c_long]
        cf.CFArrayGetValueAtIndex.restype = ctypes.c_void_p

    @staticmethod
    def _configure_security(sec: ctypes.CDLL) -> None:
        sec.SecKeychainSetUserInteractionAllowed.argtypes = [ctypes.c_bool]
        sec.SecKeychainSetUserInteractionAllowed.restype = ctypes.c_int32
        sec.SecKeychainGetUserInteractionAllowed.argtypes = [
            ctypes.POINTER(ctypes.c_bool)
        ]
        sec.SecKeychainGetUserInteractionAllowed.restype = ctypes.c_int32
        sec.SecKeychainOpen.argtypes = [
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        sec.SecKeychainOpen.restype = ctypes.c_int32
        sec.SecKeychainGetStatus.argtypes = [
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        sec.SecKeychainGetStatus.restype = ctypes.c_int32
        sec.SecKeychainFindGenericPassword.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_char_p,
            ctypes.c_uint32,
            ctypes.c_char_p,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        sec.SecKeychainFindGenericPassword.restype = ctypes.c_int32
        sec.SecKeychainItemFreeContent.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        sec.SecKeychainItemFreeContent.restype = ctypes.c_int32
        sec.SecAccessCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        sec.SecAccessCreate.restype = ctypes.c_int32
        sec.SecAccessCopyMatchingACLList.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        sec.SecAccessCopyMatchingACLList.restype = ctypes.c_void_p
        sec.SecACLSetContents.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
        ]
        sec.SecACLSetContents.restype = ctypes.c_int32
        sec.SecKeychainItemCreateFromContent.argtypes = [
            ctypes.c_uint32,
            ctypes.POINTER(_SecKeychainAttributeList),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        ]
        sec.SecKeychainItemCreateFromContent.restype = ctypes.c_int32

    def set_user_interaction_allowed(self, allowed: bool) -> int:
        return int(self._sec.SecKeychainSetUserInteractionAllowed(bool(allowed)))

    def get_user_interaction_allowed(self) -> tuple[int, bool]:
        allowed = ctypes.c_bool(True)
        st = int(self._sec.SecKeychainGetUserInteractionAllowed(ctypes.byref(allowed)))
        return st, bool(allowed.value)

    def open_keychain(self, path_utf8: bytes) -> tuple[int, int]:
        kc = ctypes.c_void_p()
        st = int(self._sec.SecKeychainOpen(path_utf8, ctypes.byref(kc)))
        return st, int(kc.value or 0)

    def get_status(self, kc_handle: int) -> tuple[int, int]:
        flags = ctypes.c_uint32(0)
        st = int(
            self._sec.SecKeychainGetStatus(
                ctypes.c_void_p(kc_handle), ctypes.byref(flags)
            )
        )
        return st, int(flags.value)

    def find_generic_password(
        self,
        kc_handle: int,
        service: bytes,
        account: bytes,
        *,
        fetch_secret: bool,
    ) -> tuple[int, bytes | None]:
        if not fetch_secret:
            item_ref = ctypes.c_void_p()
            st = int(
                self._sec.SecKeychainFindGenericPassword(
                    ctypes.c_void_p(kc_handle),
                    len(service),
                    service,
                    len(account),
                    account,
                    None,
                    None,
                    ctypes.byref(item_ref),
                )
            )
            if item_ref.value:
                self._cf.CFRelease(item_ref)
            return st, None

        pw_len = ctypes.c_uint32(0)
        pw_ptr = ctypes.c_void_p()
        st = int(
            self._sec.SecKeychainFindGenericPassword(
                ctypes.c_void_p(kc_handle),
                len(service),
                service,
                len(account),
                account,
                ctypes.byref(pw_len),
                ctypes.byref(pw_ptr),
                None,
            )
        )
        if st != ERR_SEC_SUCCESS:
            return st, None
        if not pw_ptr.value:
            return ERR_SEC_SUCCESS, b""
        try:
            secret = (
                ctypes.string_at(pw_ptr.value, pw_len.value) if pw_len.value else b""
            )
            return ERR_SEC_SUCCESS, secret
        finally:
            self._sec.SecKeychainItemFreeContent(None, pw_ptr)

    def create_access_with_empty_acl(self, description: bytes) -> tuple[int, int]:
        desc = self._cf.CFStringCreateWithCString(
            None, description, K_CF_STRING_ENCODING_UTF8
        )
        if not desc:
            return -1, 0
        try:
            empty_arr = self._cf.CFArrayCreate(
                None, None, 0, self._k_cf_type_array_callbacks
            )
            if not empty_arr:
                return -1, 0
            try:
                access = ctypes.c_void_p()
                st = int(
                    self._sec.SecAccessCreate(desc, empty_arr, ctypes.byref(access))
                )
                return st, int(access.value or 0)
            finally:
                self._cf.CFRelease(empty_arr)
        finally:
            self._cf.CFRelease(desc)

    def copy_matching_acl_list(self, access_handle: int, authorization: str) -> int:
        if authorization != "decrypt":
            raise ValueError("only the decrypt ACL may be opened")
        acls = self._sec.SecAccessCopyMatchingACLList(
            ctypes.c_void_p(access_handle), self._k_sec_acl_auth_decrypt
        )
        return int(acls or 0)

    def acl_list_count(self, acls_handle: int) -> int:
        return int(self._cf.CFArrayGetCount(ctypes.c_void_p(acls_handle)))

    def acl_list_get(self, acls_handle: int, index: int) -> int:
        return int(
            self._cf.CFArrayGetValueAtIndex(ctypes.c_void_p(acls_handle), index) or 0
        )

    def acl_set_all_applications(self, acl_handle: int, description: bytes) -> int:
        desc = self._cf.CFStringCreateWithCString(
            None, description, K_CF_STRING_ENCODING_UTF8
        )
        if not desc:
            return -1
        try:
            return int(
                self._sec.SecACLSetContents(ctypes.c_void_p(acl_handle), None, desc, 0)
            )
        finally:
            self._cf.CFRelease(desc)

    def create_generic_password(
        self,
        kc_handle: int,
        service: bytes,
        account: bytes,
        secret: bytes,
        access_handle: int,
    ) -> int:
        svc_buf = ctypes.create_string_buffer(service)
        acct_buf = ctypes.create_string_buffer(account)
        lbl_buf = ctypes.create_string_buffer(service)
        attrs = (_SecKeychainAttribute * 3)(
            _SecKeychainAttribute(
                _FOURCC_SVCE, len(service), ctypes.cast(svc_buf, ctypes.c_void_p)
            ),
            _SecKeychainAttribute(
                _FOURCC_ACCT, len(account), ctypes.cast(acct_buf, ctypes.c_void_p)
            ),
            _SecKeychainAttribute(
                _FOURCC_LABL, len(service), ctypes.cast(lbl_buf, ctypes.c_void_p)
            ),
        )
        attr_list = _SecKeychainAttributeList(3, attrs)
        secret_buf = ctypes.create_string_buffer(secret, len(secret))
        item = ctypes.c_void_p()
        try:
            st = int(
                self._sec.SecKeychainItemCreateFromContent(
                    _FOURCC_GENP,
                    ctypes.byref(attr_list),
                    len(secret),
                    ctypes.cast(secret_buf, ctypes.c_void_p),
                    ctypes.c_void_p(kc_handle),
                    ctypes.c_void_p(access_handle),
                    ctypes.byref(item),
                )
            )
        finally:
            ctypes.memset(secret_buf, 0, len(secret))
            if item.value:
                self._cf.CFRelease(item)
        return st

    def release(self, handle: int) -> None:
        if handle:
            self._cf.CFRelease(ctypes.c_void_p(handle))


def _load_darwin_bindings() -> _DarwinSecurityBindings | None:
    global _CACHED_DARWIN_BINDINGS
    if sys.platform != "darwin":
        return None
    if _CACHED_DARWIN_BINDINGS is None:
        try:
            _CACHED_DARWIN_BINDINGS = _DarwinSecurityBindings()
        except OSError, AttributeError:
            return None
    return _CACHED_DARWIN_BINDINGS


def _encode_utf8_no_nul(value: str) -> bytes | None:
    if type(value) is not str or not value or "\x00" in value:
        return None
    try:
        return value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return None


def _disable_user_interaction(bindings: _SecurityBindings) -> bool:
    st_set = bindings.set_user_interaction_allowed(False)
    st_get, allowed = bindings.get_user_interaction_allowed()
    return st_set == ERR_SEC_SUCCESS and st_get == ERR_SEC_SUCCESS and not allowed


def _classify_failure(
    bindings: _SecurityBindings, osstatus: int, kc_handle: int
) -> str:
    """Post-hoc failure classification (never used as a TOCTOU pre-check)."""
    if osstatus == ERR_SEC_DUPLICATE_ITEM:
        return "already_exists"
    status_st, flags = bindings.get_status(kc_handle)
    if status_st == ERR_SEC_NO_SUCH_KEYCHAIN:
        return "keychain_missing"
    unlocked = status_st == ERR_SEC_SUCCESS and bool(flags & K_SEC_UNLOCK_STATE_STATUS)
    if osstatus == ERR_SEC_ITEM_NOT_FOUND:
        return "key_missing"
    if osstatus in (ERR_SEC_AUTH_FAILED, ERR_SEC_INTERACTION_NOT_ALLOWED):
        return "keychain_locked" if not unlocked else "keychain_auth_failed"
    return "keychain_error"


class DarwinKeychainAdapter:
    """In-process macOS Security.framework master-key adapter."""

    __slots__ = ("_account", "_bindings", "_keychain_path", "_service")

    def __init__(
        self,
        *,
        keychain_path: Path | None = None,
        service: str,
        account: str,
        bindings: _SecurityBindings | None = None,
    ) -> None:
        self._keychain_path: Path = (
            keychain_path
            if keychain_path is not None
            else default_login_keychain_path()
        )
        self._service: str = service
        self._account: str = account
        self._bindings: _SecurityBindings | None = bindings

    def __repr__(self) -> str:
        return (
            f"DarwinKeychainAdapter(service={self._service!r}, "
            f"account={self._account!r})"
        )

    __str__ = __repr__

    def _resolve_bindings(self) -> _SecurityBindings | None:
        if self._bindings is not None:
            return self._bindings
        return _load_darwin_bindings()

    @contextmanager
    def _locked_keychain_session(
        self,
    ) -> Iterator[tuple[_SecurityBindings | None, int, bytes, bytes, str | None]]:
        """Serialize Keychain access with UI disabled and an explicit handle."""
        with _SECURITY_LOCK:
            bindings = self._resolve_bindings()
            if bindings is None:
                yield None, 0, b"", b"", "key_unavailable"
                return
            path_b = _encode_utf8_no_nul(str(self._keychain_path))
            svc_b = _encode_utf8_no_nul(self._service)
            acct_b = _encode_utf8_no_nul(self._account)
            if path_b is None or svc_b is None or acct_b is None:
                yield None, 0, b"", b"", "keychain_error"
                return
            if not _disable_user_interaction(bindings):
                yield None, 0, b"", b"", "keychain_error"
                return
            st_open, kc_handle = bindings.open_keychain(path_b)
            if st_open != ERR_SEC_SUCCESS or not kc_handle:
                yield None, 0, b"", b"", "keychain_error"
                return
            try:
                yield bindings, kc_handle, svc_b, acct_b, None
            finally:
                bindings.release(kc_handle)

    def load_master_key(self) -> KeyLoadResult:
        """Read the 32-byte master key in one noninteractive Security.framework call."""
        with self._locked_keychain_session() as (
            bindings,
            kc_handle,
            svc_b,
            acct_b,
            setup_err,
        ):
            if setup_err is not None or bindings is None:
                return KeyLoadResult(setup_err or "keychain_error")  # type: ignore[arg-type]
            st, secret = bindings.find_generic_password(
                kc_handle, svc_b, acct_b, fetch_secret=True
            )
            if st == ERR_SEC_SUCCESS:
                if type(secret) is bytes and len(secret) == MASTER_KEY_BYTES:
                    return KeyLoadResult("ok", secret)
                return KeyLoadResult("keychain_error")
            mapped = _classify_failure(bindings, st, kc_handle)
            load_status: KeyStatus = (
                mapped  # type: ignore[assignment]
                if mapped != "already_exists"
                else "keychain_error"
            )
            return KeyLoadResult(load_status)

    def check_presence(self) -> KeyPresenceStatus:
        """Metadata-only item presence check (`passwordData = NULL`, no secret read)."""
        with self._locked_keychain_session() as (
            bindings,
            kc_handle,
            svc_b,
            acct_b,
            setup_err,
        ):
            if setup_err is not None or bindings is None:
                return setup_err or "keychain_error"  # type: ignore[return-value]
            st, _ = bindings.find_generic_password(
                kc_handle, svc_b, acct_b, fetch_secret=False
            )
            if st == ERR_SEC_SUCCESS:
                return "present"
            mapped = _classify_failure(bindings, st, kc_handle)
            if mapped in {"key_missing", "keychain_missing"}:
                return mapped  # type: ignore[return-value]
            return "keychain_error"

    @staticmethod
    def _configure_decrypt_acl(
        bindings: _SecurityBindings, access_handle: int, description: bytes
    ) -> bool:
        acls = bindings.copy_matching_acl_list(access_handle, "decrypt")
        if not acls:
            return False
        try:
            count = bindings.acl_list_count(acls)
            if count < 1:
                return False
            for idx in range(count):
                acl = bindings.acl_list_get(acls, idx)
                if not acl:
                    return False
                if (
                    bindings.acl_set_all_applications(acl, description)
                    != ERR_SEC_SUCCESS
                ):
                    return False
            return True
        finally:
            bindings.release(acls)

    def store_master_key(self, master_key: bytes) -> KeyWriteStatus:
        """Create the item atomically with all-apps decrypt ACL and empty change ACL."""
        validated = validate_master_key(master_key)
        with self._locked_keychain_session() as (
            bindings,
            kc_handle,
            svc_b,
            acct_b,
            setup_err,
        ):
            if setup_err is not None or bindings is None:
                return setup_err or "keychain_error"  # type: ignore[return-value]
            st_acc, access_handle = bindings.create_access_with_empty_acl(svc_b)
            if st_acc != ERR_SEC_SUCCESS or not access_handle:
                return "keychain_error"
            try:
                if not self._configure_decrypt_acl(bindings, access_handle, svc_b):
                    return "keychain_error"
                st_create = bindings.create_generic_password(
                    kc_handle, svc_b, acct_b, validated, access_handle
                )
            finally:
                bindings.release(access_handle)
            if st_create == ERR_SEC_SUCCESS:
                return "ok"
            mapped = _classify_failure(bindings, st_create, kc_handle)
            if mapped == "key_missing":
                return "keychain_error"
            return mapped  # type: ignore[return-value]


def keychain_adapter(
    service: str, account: str, *, platform: str | None = None
) -> KeyLifecycleAdapter:
    """Compose the real Keychain adapter on Darwin and fail closed elsewhere."""
    target = sys.platform if platform is None else platform
    if target == "darwin":
        return DarwinKeychainAdapter(service=service, account=account)
    return UnsupportedPlatformKeyAdapter()
