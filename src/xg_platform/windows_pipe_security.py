"""Native live security verification for Windows Named Pipe file objects."""
from __future__ import annotations
import ctypes
import os
from .windows_service_identity import validate_service_sid, SYSTEM_SID

SE_FILE_OBJECT=1
OWNER_SECURITY_INFORMATION=0x1
DACL_SECURITY_INFORMATION=0x4
SE_DACL_PRESENT=0x4
SE_DACL_DEFAULTED=0x8
SE_DACL_PROTECTED=0x1000
ACCESS_ALLOWED_ACE_TYPE=0
ACL_SIZE_INFORMATION_CLASS=2
# GetSecurityInfo returns the object-type-mapped access mask for a Named Pipe
# file object. SDDL GA is mapped by the object manager to FILE_ALL_ACCESS.
PIPE_FILE_ALL_ACCESS=0x001F01FF

class PipeSecurityVerificationError(RuntimeError): pass

def validate_pipe_acl_entries(entries, expected_service_sid):
    expected=validate_service_sid(expected_service_sid)
    try: values=tuple(entries)
    except TypeError as exc: raise PipeSecurityVerificationError("pipe DACL entries are malformed") from exc
    if len(values)!=2: raise PipeSecurityVerificationError("pipe DACL must contain exactly two ACEs")
    seen=set()
    for entry in values:
        if not isinstance(entry,tuple) or len(entry)!=4: raise PipeSecurityVerificationError("pipe ACE shape is invalid")
        sid,mask,kind,flags=entry
        if not isinstance(sid,str) or not sid: raise PipeSecurityVerificationError("pipe ACE SID is invalid")
        if type(mask) is not int or mask!=PIPE_FILE_ALL_ACCESS: raise PipeSecurityVerificationError("pipe ACE rights are not exact mapped FILE_ALL_ACCESS")
        if kind!="ALLOW" or type(flags) is not int or flags!=0: raise PipeSecurityVerificationError("pipe DACL contains deny, inherited, or flagged ACE")
        if sid in seen: raise PipeSecurityVerificationError("pipe DACL contains duplicate trustees")
        seen.add(sid)
    if seen!={SYSTEM_SID,expected}: raise PipeSecurityVerificationError("pipe DACL must grant only SYSTEM and the exact service SID")
    return frozenset(seen)

def _validated_sid_length_from_ace_header(sid_header: bytes, ace_size: int) -> int:
    """Validate the bounded SID header before any Win32 SID helper dereferences it."""
    if not isinstance(sid_header, bytes) or len(sid_header) != 8:
        raise PipeSecurityVerificationError("truncated SID header in pipe ACE")
    if type(ace_size) is not int or ace_size < 16 or ace_size % 4:
        raise PipeSecurityVerificationError("invalid pipe ACE size")
    revision, sub_authority_count = sid_header[0], sid_header[1]
    if revision != 1 or sub_authority_count > 15:
        raise PipeSecurityVerificationError("invalid SID revision or sub-authority count")
    sid_length = 8 + (4 * sub_authority_count)
    if 8 + sid_length != ace_size:
        raise PipeSecurityVerificationError("SID length does not match the bounded ACE size")
    return sid_length


def _validate_acl_byte_accounting(ace_count: int, acl_bytes_in_use: int, ace_sizes) -> None:
    """Require the reported ACE list to consume the complete used ACL region."""
    try:
        sizes = tuple(ace_sizes)
    except TypeError as exc:
        raise PipeSecurityVerificationError("pipe ACL ACE-size list is malformed") from exc
    if type(ace_count) is not int or ace_count != len(sizes):
        raise PipeSecurityVerificationError("pipe ACL ACE count is inconsistent")
    if type(acl_bytes_in_use) is not int or acl_bytes_in_use < 8:
        raise PipeSecurityVerificationError("pipe ACL used-byte count is invalid")
    consumed = 8
    for size in sizes:
        if type(size) is not int or size < 8 or size % 4:
            raise PipeSecurityVerificationError("pipe ACL contains an invalid ACE size")
        if size > acl_bytes_in_use - consumed:
            raise PipeSecurityVerificationError("pipe ACL ACE sizes exceed the used ACL region")
        consumed += size
    if consumed != acl_bytes_in_use:
        raise PipeSecurityVerificationError("pipe ACL contains unaccounted used bytes")


def validate_pipe_owner_sid(owner_sid, expected_service_sid):
    expected=validate_service_sid(expected_service_sid)
    if not isinstance(owner_sid,str) or owner_sid.upper() not in {SYSTEM_SID,expected}:
        raise PipeSecurityVerificationError("pipe owner is not SYSTEM or the pinned service SID")
    return owner_sid.upper()

class Win32PipeSecurityVerifier:
    def __init__(self):
        if os.name!="nt": raise PipeSecurityVerificationError("live pipe security verification requires Windows")
        from ctypes import wintypes
        self.ctypes=ctypes;self.w=wintypes
        self.advapi=ctypes.WinDLL("advapi32",use_last_error=True)
        self.kernel=ctypes.WinDLL("kernel32",use_last_error=True)
        class ACL_SIZE_INFORMATION(ctypes.Structure):
            _fields_=[("AceCount",wintypes.DWORD),("AclBytesInUse",wintypes.DWORD),("AclBytesFree",wintypes.DWORD)]
        class ACE_HEADER(ctypes.Structure):
            _fields_=[("AceType",ctypes.c_ubyte),("AceFlags",ctypes.c_ubyte),("AceSize",wintypes.WORD)]
        self.acl_info_type=ACL_SIZE_INFORMATION;self.ace_header_type=ACE_HEADER
        self.get_security_info=self.advapi.GetSecurityInfo
        self.get_security_info.restype=wintypes.DWORD
        self.get_security_info.argtypes=[wintypes.HANDLE,ctypes.c_int,wintypes.DWORD,ctypes.POINTER(ctypes.c_void_p),ctypes.POINTER(ctypes.c_void_p),ctypes.POINTER(ctypes.c_void_p),ctypes.POINTER(ctypes.c_void_p),ctypes.POINTER(ctypes.c_void_p)]
        self.get_control=self.advapi.GetSecurityDescriptorControl
        self.get_control.restype=wintypes.BOOL
        self.get_control.argtypes=[ctypes.c_void_p,ctypes.POINTER(wintypes.WORD),ctypes.POINTER(wintypes.DWORD)]
        self.get_acl_info=self.advapi.GetAclInformation
        self.get_acl_info.restype=wintypes.BOOL
        self.get_acl_info.argtypes=[ctypes.c_void_p,ctypes.c_void_p,wintypes.DWORD,ctypes.c_int]
        self.get_ace=self.advapi.GetAce
        self.get_ace.restype=wintypes.BOOL
        self.get_ace.argtypes=[ctypes.c_void_p,wintypes.DWORD,ctypes.POINTER(ctypes.c_void_p)]
        self.sid_to_string=self.advapi.ConvertSidToStringSidW
        self.sid_to_string.restype=wintypes.BOOL
        self.sid_to_string.argtypes=[ctypes.c_void_p,ctypes.POINTER(wintypes.LPWSTR)]
        self.get_length_sid=self.advapi.GetLengthSid
        self.get_length_sid.restype=wintypes.DWORD
        self.get_length_sid.argtypes=[ctypes.c_void_p]
        self.local_free=self.kernel.LocalFree
        self.local_free.restype=wintypes.HLOCAL
        self.local_free.argtypes=[wintypes.HLOCAL]
    def _sid_text(self,pointer):
        text=self.w.LPWSTR()
        if not self.sid_to_string(pointer,ctypes.byref(text)): raise PipeSecurityVerificationError("ConvertSidToStringSidW failed")
        try:return text.value
        finally:
            if self.local_free(text): raise PipeSecurityVerificationError("LocalFree failed for SID string")
    def verify_live_security(self,handle,policy):
        from .windows_pipe_server_factory import PipeServerSecurityError
        descriptor=ctypes.c_void_p();owner=ctypes.c_void_p();dacl=ctypes.c_void_p()
        try:
            error=int(self.get_security_info(handle,SE_FILE_OBJECT,OWNER_SECURITY_INFORMATION|DACL_SECURITY_INFORMATION,ctypes.byref(owner),None,ctypes.byref(dacl),None,ctypes.byref(descriptor)))
            if error: raise PipeSecurityVerificationError(f"GetSecurityInfo(SE_FILE_OBJECT) failed (Win32 error {error})")
            if not descriptor.value or not dacl.value: raise PipeSecurityVerificationError("pipe security descriptor has absent or NULL DACL")
            control=self.w.WORD();revision=self.w.DWORD()
            if not self.get_control(descriptor,ctypes.byref(control),ctypes.byref(revision)): raise PipeSecurityVerificationError("GetSecurityDescriptorControl failed")
            required=SE_DACL_PRESENT|SE_DACL_PROTECTED
            if (control.value&required)!=required or (control.value&SE_DACL_DEFAULTED): raise PipeSecurityVerificationError("pipe DACL is absent, defaulted, or not protected")
            info=self.acl_info_type()
            if not self.get_acl_info(dacl,ctypes.byref(info),ctypes.sizeof(info),ACL_SIZE_INFORMATION_CLASS): raise PipeSecurityVerificationError("GetAclInformation failed")
            entries=[]
            ace_sizes=[]
            acl_bytes_in_use=int(info.AclBytesInUse)
            acl_header_size=8
            if acl_bytes_in_use < acl_header_size: raise PipeSecurityVerificationError("truncated pipe ACL")
            consumed=acl_header_size
            for index in range(int(info.AceCount)):
                ace=ctypes.c_void_p()
                if not self.get_ace(dacl,index,ctypes.byref(ace)) or not ace.value: raise PipeSecurityVerificationError("GetAce failed")
                header=ctypes.cast(ace,ctypes.POINTER(self.ace_header_type)).contents
                ace_size=int(header.AceSize)
                ace_sizes.append(ace_size)
                if ace_size < 8 or ace_size % 4 or ace_size > acl_bytes_in_use-consumed:
                    raise PipeSecurityVerificationError("pipe ACE exceeds the bounded ACL buffer")
                if header.AceType!=ACCESS_ALLOWED_ACE_TYPE:
                    entries.append(("<unsupported>",-1,"DENY_OR_UNSUPPORTED",int(header.AceFlags)))
                    consumed += ace_size
                    continue
                if ace_size < 16: raise PipeSecurityVerificationError("truncated allowed pipe ACE SID")
                mask=int(ctypes.c_uint32.from_address(ace.value+4).value)
                sid_pointer=ctypes.c_void_p(ace.value+8)
                sid_header=ctypes.string_at(sid_pointer,8)
                expected_sid_length=_validated_sid_length_from_ace_header(sid_header,ace_size)
                sid_length=int(self.get_length_sid(sid_pointer))
                if sid_length!=expected_sid_length: raise PipeSecurityVerificationError("pipe ACE SID length mismatch")
                entries.append((self._sid_text(sid_pointer),mask,"ALLOW",int(header.AceFlags)))
                consumed += ace_size
            _validate_acl_byte_accounting(int(info.AceCount),acl_bytes_in_use,ace_sizes)
            validate_pipe_acl_entries(entries,policy.service_sid)
            if not owner.value: raise PipeSecurityVerificationError("pipe security descriptor has no owner")
            validate_pipe_owner_sid(self._sid_text(owner),policy.service_sid)
            return True
        except BaseException as exc:
            raise PipeServerSecurityError("live Named Pipe DACL/Owner verification failed") from exc
        finally:
            if descriptor.value and self.local_free(descriptor): raise PipeSecurityVerificationError("LocalFree failed for pipe security descriptor")
