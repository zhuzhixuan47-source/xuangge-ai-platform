import unittest
import inspect
from xg_platform.windows_pipe_server_factory import Win32PipeServerApi
from xg_platform.windows_pipe_security import (
    PIPE_FILE_ALL_ACCESS, PipeSecurityVerificationError, validate_pipe_acl_entries,
    validate_pipe_owner_sid, SE_FILE_OBJECT,
    _validated_sid_length_from_ace_header, _validate_acl_byte_accounting)
SID="S-1-5-80-1799448623-2245321918-2586665950-187718447-2671723986"
SYSTEM="S-1-5-18"
class PipeSecurityValidationTests(unittest.TestCase):
    def test_native_server_api_has_no_verifier_override_parameter(self):
        self.assertEqual(tuple(inspect.signature(Win32PipeServerApi).parameters), ())
    def test_file_object_security_information_is_selected(self):
        self.assertEqual(SE_FILE_OBJECT,1)
    def test_exact_system_and_service_mapped_file_all_access_allow_entries(self):
        entries=((SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0),(SID,PIPE_FILE_ALL_ACCESS,"ALLOW",0))
        self.assertEqual(validate_pipe_acl_entries(entries,SID),frozenset({SYSTEM,SID}))
    def test_rejects_broad_trustees_and_extra_ace(self):
        for entries in (
            ((SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0),("S-1-5-11",PIPE_FILE_ALL_ACCESS,"ALLOW",0)),
            ((SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0),(SID,PIPE_FILE_ALL_ACCESS,"ALLOW",0),("S-1-5-32-544",PIPE_FILE_ALL_ACCESS,"ALLOW",0)),
        ):
            with self.assertRaises(PipeSecurityVerificationError):validate_pipe_acl_entries(entries,SID)
    def test_rejects_wrong_mask_deny_inherited_duplicate_and_malformed(self):
        cases=(
            ((SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0),(SID,0x10000000,"ALLOW",0)),
            ((SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0),(SID,PIPE_FILE_ALL_ACCESS,"DENY",0)),
            ((SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0),(SID,PIPE_FILE_ALL_ACCESS,"ALLOW",1)),
            ((SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0),(SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0)),
            ((SYSTEM,PIPE_FILE_ALL_ACCESS,"ALLOW",0),("bad",PIPE_FILE_ALL_ACCESS,"ALLOW",0)),
        )
        for entries in cases:
            with self.assertRaises(PipeSecurityVerificationError):validate_pipe_acl_entries(entries,SID)
    def test_sid_header_is_bounded_before_win32_sid_dereference(self):
        # Revision 1, one sub-authority, six-byte identifier authority.
        self.assertEqual(_validated_sid_length_from_ace_header(bytes((1,1,0,0,0,0,0,5)),20),12)
        bad=((bytes((1,1,0,0,0,0,0,5)),16),
             (bytes((1,2,0,0,0,0,0,5)),20),
             (bytes((2,1,0,0,0,0,0,5)),20),
             (bytes((1,16,0,0,0,0,0,5)),72))
        for header,size in bad:
            with self.assertRaises(PipeSecurityVerificationError):
                _validated_sid_length_from_ace_header(header,size)

    def test_sid_header_rejects_truncation_and_unaligned_ace(self):
        for header,size in ((b'\x01\x00',16),(bytes((1,0,0,0,0,0,0,5)),17)):
            with self.assertRaises(PipeSecurityVerificationError):
                _validated_sid_length_from_ace_header(header,size)

    def test_acl_used_bytes_must_match_exact_ace_inventory(self):
        _validate_acl_byte_accounting(2, 8 + 20 + 28, (20, 28))
        bad=((2, 8 + 20 + 28, (20,)),
             (2, 8 + 20 + 28, (20, 24)),
             (1, 8 + 20 + 28, (20, 28)),
             (2, 8 + 20 + 28 + 4, (20, 28)),
             (1, 8 + 20, (19,)),
             (1, 7, ()))
        for count, used, sizes in bad:
            with self.assertRaises(PipeSecurityVerificationError):
                _validate_acl_byte_accounting(count, used, sizes)

    def test_owner_must_be_system_or_exact_service_sid(self):
        self.assertEqual(validate_pipe_owner_sid(SYSTEM,SID),SYSTEM)
        self.assertEqual(validate_pipe_owner_sid(SID,SID),SID)
        for owner in ("S-1-5-32-544","S-1-5-11",None,"bad"):
            with self.assertRaises(PipeSecurityVerificationError):validate_pipe_owner_sid(owner,SID)
if __name__=="__main__":unittest.main()
