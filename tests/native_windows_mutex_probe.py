"""Opt-in native Windows Global Mutex probes; temporary objects only.

This probe uses the interactive test process default security for contention and
an explicit synthetic-SID DACL for a negative access check. It does NOT validate
the real Guardian service SID, SCM, cross-session logons, or production ACLs.
Run: py -3.12 tests/native_windows_mutex_probe.py
"""
import ctypes
import json
import os
import pathlib
import subprocess
import sys
import tempfile
import time
import uuid
from ctypes import wintypes

if os.name != "nt":
    raise SystemExit("Windows only")

k = ctypes.WinDLL("kernel32", use_last_error=True)
a = ctypes.WinDLL("advapi32", use_last_error=True)
k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_int, wintypes.LPCWSTR]
k.CreateMutexW.restype = ctypes.c_void_p
k.OpenMutexW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
k.OpenMutexW.restype = ctypes.c_void_p
k.WaitForSingleObject.argtypes = [ctypes.c_void_p, wintypes.DWORD]
k.WaitForSingleObject.restype = wintypes.DWORD
k.ReleaseMutex.argtypes = [ctypes.c_void_p]
k.ReleaseMutex.restype = wintypes.BOOL
k.CloseHandle.argtypes = [ctypes.c_void_p]
k.CloseHandle.restype = wintypes.BOOL
k.ProcessIdToSessionId.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
k.ProcessIdToSessionId.restype = wintypes.BOOL
k.CreateMutexExW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD]
k.CreateMutexExW.restype = ctypes.c_void_p
k.LocalFree.argtypes = [ctypes.c_void_p]
k.LocalFree.restype = ctypes.c_void_p
a.ConvertStringSecurityDescriptorToSecurityDescriptorW.argtypes = [
    wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(ctypes.c_void_p),
    ctypes.POINTER(wintypes.DWORD)]
a.ConvertStringSecurityDescriptorToSecurityDescriptorW.restype = wintypes.BOOL

WAIT_OBJECT_0 = 0
WAIT_ABANDONED = 0x80
WAIT_TIMEOUT = 0x102

class SECURITY_ATTRIBUTES(ctypes.Structure):
    _fields_ = [("nLength", wintypes.DWORD), ("lpSecurityDescriptor", ctypes.c_void_p),
                ("bInheritHandle", wintypes.BOOL)]

def check(ok, label):
    if not ok:
        raise RuntimeError(f"{label}: Win32 error {ctypes.get_last_error()}")

def worker(name, marker, loops):
    handle = k.CreateMutexW(None, 0, name)
    check(bool(handle), "worker CreateMutexW")
    acquired = 0
    try:
        for _ in range(loops):
            result = k.WaitForSingleObject(handle, 15000)
            if result not in (WAIT_OBJECT_0, WAIT_ABANDONED):
                raise RuntimeError(f"worker wait returned {hex(result)}")
            fd = None
            marker_owned = False
            try:
                fd = os.open(marker, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                marker_owned = True
                os.write(fd, str(os.getpid()).encode())
                acquired += 1
                time.sleep(0.004)
            except FileExistsError as exc:
                raise RuntimeError("OVERLAP: active marker already exists") from exc
            finally:
                if fd is not None:
                    os.close(fd)
                # Never remove a marker created by a different contender.
                if marker_owned:
                    try:
                        os.unlink(marker)
                    except FileNotFoundError:
                        pass
                check(k.ReleaseMutex(handle), "worker ReleaseMutex")
    finally:
        check(k.CloseHandle(handle), "worker CloseHandle")
    print(f"WORKER_PASS pid={os.getpid()} acquisitions={acquired}", flush=True)

def timeout_child(name, signal_path):
    handle = k.OpenMutexW(0x00100001, False, name)
    check(bool(handle), "child OpenMutexW")
    try:
        first = k.WaitForSingleObject(handle, 150)
        if first != WAIT_TIMEOUT:
            raise RuntimeError(f"expected WAIT_TIMEOUT, got {hex(first)}")
        pathlib.Path(signal_path).write_text("timeout-confirmed", encoding="ascii")
        second = k.WaitForSingleObject(handle, 5000)
        if second != WAIT_OBJECT_0:
            raise RuntimeError(f"expected acquire after release, got {hex(second)}")
        check(k.ReleaseMutex(handle), "child ReleaseMutex")
        print("CHILD_TIMEOUT_THEN_ACQUIRE=PASS", flush=True)
    finally:
        check(k.CloseHandle(handle), "child CloseHandle")

def probe_multiprocess_stress(folder):
    name = "Global\\XGGuardianNativeStress_" + uuid.uuid4().hex
    marker = str(folder / "active.marker")
    processes = [subprocess.Popen([sys.executable, __file__, "worker", name, marker, "30"],
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
                 for _ in range(8)]
    results = []
    for process in processes:
        output, _ = process.communicate(timeout=90)
        print(output, end="")
        results.append(process.returncode)
    if any(code != 0 for code in results):
        raise RuntimeError("one or more native mutex workers failed")
    if os.path.exists(marker):
        raise RuntimeError("active marker leaked after stress")
    print("MULTIPROCESS_NATIVE_STRESS=PASS workers=8 acquisitions=240 overlap=0 namespace=Global")

def probe_marker_ownership_guard(folder):
    """A losing contender must not unlink the winner's active marker."""
    name = "Global\\XGGuardianMarkerOwnership_" + uuid.uuid4().hex
    marker = folder / "preexisting_active.marker"
    sentinel = b"owned-by-another-contender"
    marker.write_bytes(sentinel)
    process = subprocess.run(
        [sys.executable, __file__, "worker", name, str(marker), "1"],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=15,
    )
    if process.returncode == 0 or "OVERLAP: active marker already exists" not in process.stdout:
        raise RuntimeError("marker ownership negative control did not detect the pre-existing marker")
    if not marker.exists() or marker.read_bytes() != sentinel:
        raise RuntimeError("losing contender removed or modified another contender's marker")
    marker.unlink()
    print("NATIVE_MARKER_OWNERSHIP_GUARD=PASS loser_preserved_foreign_marker")


def probe_timeout_recovery(folder):
    name = "Global\\XGGuardianTimeout_" + uuid.uuid4().hex
    signal_path = str(folder / "timeout.signal")
    handle = k.CreateMutexW(None, 0, name)
    check(bool(handle), "parent CreateMutexW")
    process = None
    try:
        if k.WaitForSingleObject(handle, 5000) != WAIT_OBJECT_0:
            raise RuntimeError("parent failed to acquire mutex")
        process = subprocess.Popen([sys.executable, __file__, "timeout-child", name, signal_path],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 10
        while not os.path.exists(signal_path) and time.time() < deadline:
            time.sleep(0.02)
        if not os.path.exists(signal_path):
            raise RuntimeError("child did not confirm WAIT_TIMEOUT")
        check(k.ReleaseMutex(handle), "parent ReleaseMutex")
        output, _ = process.communicate(timeout=10)
        print(output, end="")
        if process.returncode != 0:
            raise RuntimeError(f"timeout child exit={process.returncode}")
        print("NATIVE_WAIT_TIMEOUT_AND_RECOVERY=PASS")
    finally:
        check(k.CloseHandle(handle), "parent CloseHandle")
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()

def abandon_child(name, signal_path):
    handle = k.OpenMutexW(0x00100001, False, name)
    check(bool(handle), "abandon child OpenMutexW")
    result = k.WaitForSingleObject(handle, 10000)
    if result != WAIT_OBJECT_0:
        raise RuntimeError(f"abandon child expected normal acquire, got {hex(result)}")
    pathlib.Path(signal_path).write_text("owner-acquired", encoding="ascii")
    # Deliberately terminate the process without ReleaseMutex or CloseHandle.
    # The kernel must mark the mutex abandoned when the owning thread exits.
    os._exit(0)

def probe_wait_abandoned(folder):
    name = "Global\\XGGuardianAbandoned_" + uuid.uuid4().hex
    signal_path = str(folder / "abandoned.signal")
    parent = k.CreateMutexW(None, 0, name)
    check(bool(parent), "abandoned parent CreateMutexW")
    process = None
    try:
        process = subprocess.Popen([sys.executable, __file__, "abandon-child", name, signal_path],
                                   stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        deadline = time.time() + 10
        while not os.path.exists(signal_path) and time.time() < deadline:
            time.sleep(0.02)
        if not os.path.exists(signal_path):
            raise RuntimeError("child did not signal mutex ownership before termination")
        _, _ = process.communicate(timeout=10)
        if process.returncode != 0:
            raise RuntimeError(f"abandon child exit={process.returncode}")
        result = k.WaitForSingleObject(parent, 5000)
        if result != WAIT_ABANDONED:
            raise RuntimeError(f"expected WAIT_ABANDONED, got {hex(result)}")
        check(k.ReleaseMutex(parent), "release abandoned mutex after recovery")
        print("NATIVE_TWO_PROCESS_WAIT_ABANDONED=PASS")
    finally:
        check(k.CloseHandle(parent), "abandoned parent CloseHandle")
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()

def probe_access_denied():
    name = "Global\\XGGuardianDenied_" + uuid.uuid4().hex
    synthetic_sid = "S-1-5-80-123456789-234567890-345678901-456789012-567890123"
    sddl = f"D:P(A;;0x00120001;;;SY)(A;;0x00120001;;;{synthetic_sid})"
    descriptor = ctypes.c_void_p()
    size = wintypes.DWORD()
    check(a.ConvertStringSecurityDescriptorToSecurityDescriptorW(
        sddl, 1, ctypes.byref(descriptor), ctypes.byref(size)), "convert test SDDL")
    attributes = SECURITY_ATTRIBUTES(ctypes.sizeof(SECURITY_ATTRIBUTES), descriptor, False)
    handle = None
    try:
        handle = k.CreateMutexExW(ctypes.byref(attributes), name, 0, 0)
        check(bool(handle), "CreateMutexExW zero-access test object")
        opened = k.OpenMutexW(0x00100001, False, name)
        if opened:
            k.CloseHandle(opened)
            raise RuntimeError("restricted DACL unexpectedly granted interactive token access")
        error = ctypes.get_last_error()
        if error != 5:
            raise RuntimeError(f"expected ERROR_ACCESS_DENIED=5, got {error}")
        print("NATIVE_MUTEX_ACCESS_DENIED=PASS error=5 requested=0x00100001")
    finally:
        if handle:
            check(k.CloseHandle(handle), "close restricted test mutex")
        if descriptor.value:
            k.LocalFree(descriptor)
    print("RESTRICTED_GLOBAL_MUTEX_CLEANUP=PASS")

def current_session_id():
    value = wintypes.DWORD()
    check(k.ProcessIdToSessionId(os.getpid(), ctypes.byref(value)), "ProcessIdToSessionId")
    return value.value

def cross_session_owner(folder):
    """Owner half of an opt-in two-interactive-session namespace probe."""
    suffix = uuid.uuid4().hex
    global_name = "Global\\XGGuardianCrossSession_" + suffix
    local_name = "Local\\XGGuardianCrossSession_" + suffix
    global_handle = k.CreateMutexW(None, 1, global_name)
    check(bool(global_handle), "cross-session owner Create Global Mutex")
    local_handle = k.CreateMutexW(None, 1, local_name)
    if not local_handle:
        k.ReleaseMutex(global_handle)
        k.CloseHandle(global_handle)
        check(False, "cross-session owner Create Local Mutex")
    manifest = {"global_name": global_name, "local_name": local_name,
                "owner_session_id": current_session_id(), "owner_pid": os.getpid()}
    manifest_path = folder / "cross_session_manifest.json"
    (folder / "owner_ready.signal").write_text("ready", encoding="ascii")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    print("CROSS_SESSION_OWNER_READY=" + json.dumps(manifest), flush=True)
    try:
        deadline = time.time() + 180
        client_ready = folder / "client_ready.signal"
        while not client_ready.exists() and time.time() < deadline:
            time.sleep(0.1)
        if not client_ready.exists():
            raise RuntimeError("cross-session client did not become ready within 180 seconds")
        check(k.ReleaseMutex(global_handle), "cross-session owner Release Global")
        check(k.ReleaseMutex(local_handle), "cross-session owner Release Local")
        (folder / "owner_released.signal").write_text("released", encoding="ascii")
        result_path = folder / "client_result.json"
        deadline = time.time() + 30
        while not result_path.exists() and time.time() < deadline:
            time.sleep(0.1)
        if not result_path.exists():
            raise RuntimeError("cross-session client did not report result")
        result = json.loads(result_path.read_text(encoding="utf-8"))
        if result.get("global_namespace_visible") is not True or result.get("local_namespace_isolated") is not True or result.get("global_reacquired_after_release") is not True:
            raise RuntimeError("cross-session namespace assertions failed: " + repr(result))
        print("CROSS_SESSION_NAMESPACE_PROBE=PASS " + json.dumps(result), flush=True)
    finally:
        check(k.CloseHandle(global_handle), "cross-session owner Close Global")
        check(k.CloseHandle(local_handle), "cross-session owner Close Local")

def cross_session_client(folder):
    """Client half; MUST be launched from a distinct interactive logon session."""
    manifest_path = folder / "cross_session_manifest.json"
    deadline = time.time() + 30
    while not manifest_path.exists() and time.time() < deadline:
        time.sleep(0.1)
    if not manifest_path.exists():
        raise RuntimeError("owner manifest not found")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    client_session = current_session_id()
    owner_session = int(manifest["owner_session_id"])
    if client_session == owner_session:
        raise RuntimeError("REFUSED: client is in the same Windows session; cross-session evidence would be invalid")
    local = k.OpenMutexW(0x00100001, False, manifest["local_name"])
    local_error = ctypes.get_last_error()
    if local:
        k.CloseHandle(local)
        raise RuntimeError("Local namespace unexpectedly visible across distinct sessions")
    if local_error != 2:
        raise RuntimeError(f"expected ERROR_FILE_NOT_FOUND=2 for other session Local mutex, got {local_error}")
    global_handle = k.OpenMutexW(0x00100001, False, manifest["global_name"])
    check(bool(global_handle), "cross-session Open Global Mutex")
    try:
        first = k.WaitForSingleObject(global_handle, 150)
        if first != WAIT_TIMEOUT:
            raise RuntimeError(f"expected owner-held Global mutex timeout, got {hex(first)}")
        (folder / "client_ready.signal").write_text("ready", encoding="ascii")
        release_signal = folder / "owner_released.signal"
        deadline = time.time() + 30
        while not release_signal.exists() and time.time() < deadline:
            time.sleep(0.1)
        if not release_signal.exists():
            raise RuntimeError("owner did not release Global mutex")
        second = k.WaitForSingleObject(global_handle, 5000)
        if second != WAIT_OBJECT_0:
            raise RuntimeError(f"expected Global mutex acquire after owner release, got {hex(second)}")
        check(k.ReleaseMutex(global_handle), "cross-session client Release Global")
        result = {"owner_session_id": owner_session, "client_session_id": client_session,
                  "global_namespace_visible": True, "local_namespace_isolated": True,
                  "global_reacquired_after_release": True, "local_open_error": local_error}
        (folder / "client_result.json").write_text(json.dumps(result), encoding="utf-8")
        print("CROSS_SESSION_CLIENT_PASS=" + json.dumps(result), flush=True)
    finally:
        check(k.CloseHandle(global_handle), "cross-session client Close Global")

def main():
    if len(sys.argv) > 1 and sys.argv[1] == "worker":
        worker(sys.argv[2], sys.argv[3], int(sys.argv[4]))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "timeout-child":
        timeout_child(sys.argv[2], sys.argv[3])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "abandon-child":
        abandon_child(sys.argv[2], sys.argv[3])
        return
    if len(sys.argv) > 1 and sys.argv[1] == "cross-session-owner":
        cross_session_owner(pathlib.Path(sys.argv[2]))
        return
    if len(sys.argv) > 1 and sys.argv[1] == "cross-session-client":
        cross_session_client(pathlib.Path(sys.argv[2]))
        return
    with tempfile.TemporaryDirectory(prefix="xg_mutex_native_probe_") as temporary:
        folder = pathlib.Path(temporary)
        probe_multiprocess_stress(folder)
        probe_marker_ownership_guard(folder)
        probe_timeout_recovery(folder)
        probe_wait_abandoned(folder)
        probe_access_denied()
    print("NATIVE_WINDOWS_MUTEX_PROBES=ALL_PASS")

if __name__ == "__main__":
    main()
