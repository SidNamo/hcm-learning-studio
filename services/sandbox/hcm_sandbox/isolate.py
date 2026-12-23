"""일회성 자식 프로세스 격리: 새 임시 폴더·빈 환경변수·자원 제한·seccomp(네트워크·ptrace·kill·프로세스 관찰 차단).

컨테이너 격리(비루트·읽기 전용·capability 제거·network none)에 더하는 두 번째 층이다. 완전한 보안 경계라고 주장하지 않는다.
"""
from __future__ import annotations

import ctypes
import os
import platform
import resource
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time

PR_SET_NO_NEW_PRIVS, PR_SET_SECCOMP, PR_SET_DUMPABLE = 38, 22, 4
_libc = ctypes.CDLL(None, use_errno=True)
# 아키텍처별 시스템 호출 번호
_NR = {
    "x86_64": (0xC000003E, {"socket": 41, "connect": 42, "bind": 49, "listen": 50, "sendto": 44, "sendmsg": 46, "ptrace": 101, "kill": 62, "tkill": 200, "process_vm_readv": 310, "process_vm_writev": 311, "mount": 165, "umount2": 166,
                            "unshare": 272, "setns": 308, "bpf": 321, "keyctl": 250, "add_key": 248, "request_key": 249, "io_uring_setup": 425, "pidfd_send_signal": 424, "pidfd_getfd": 438, "perf_event_open": 298, "userfaultfd": 323, "setsid": 112, "setpgid": 109}),
    "aarch64": (0xC00000B7, {"socket": 198, "connect": 203, "bind": 200, "listen": 201, "sendto": 206, "sendmsg": 211, "ptrace": 117, "kill": 129, "tkill": 130, "process_vm_readv": 270, "process_vm_writev": 271, "mount": 40, "umount2": 39,
                             "unshare": 97, "setns": 268, "bpf": 280, "keyctl": 219, "add_key": 217, "request_key": 218, "io_uring_setup": 425, "pidfd_send_signal": 424, "pidfd_getfd": 438, "perf_event_open": 241, "userfaultfd": 282, "setsid": 157, "setpgid": 154}),
}


class _Fprog(ctypes.Structure):
    _fields_ = [("len", ctypes.c_ushort), ("filter", ctypes.c_void_p)]


def _bpf():
    arch = _NR.get(platform.machine())
    if not arch:
        return None
    audit, nrs = arch
    deny = sorted(set(nrs.values()))
    ins = lambda code, jt, jf, k: struct.pack("HBBI", code, jt, jf, k)
    p = [ins(0x20, 0, 0, 4), ins(0x15, 1, 0, audit), ins(0x06, 0, 0, 0x80000000), ins(0x20, 0, 0, 0)]  # 다른 ABI 는 종료
    if platform.machine() == "x86_64":
        p += [ins(0x35, 0, 1, 0x40000000), ins(0x06, 0, 0, 0x80000000)]  # x32 ABI 차단
    for i, n in enumerate(deny):
        p.append(ins(0x15, len(deny) - i, 0, n))
    p += [ins(0x06, 0, 0, 0x7FFF0000), ins(0x06, 0, 0, 0x00050000 | 1)]  # 허용 / EPERM
    return b"".join(p), len(p)


_PROG = _bpf()
if _PROG:
    _BUF = ctypes.create_string_buffer(_PROG[0], len(_PROG[0]))
    _FP = _Fprog(_PROG[1], ctypes.cast(_BUF, ctypes.c_void_p).value)


def supported() -> bool:
    return _PROG is not None and sys.platform == "linux"


def harden_self():
    """서비스 프로세스의 메모리·환경을 같은 uid 의 자식이 읽지 못하게 한다."""
    _libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)


def _child(mem, cpu, procs, fsize):
    def f():
        os.setsid()
        for r, v in ((resource.RLIMIT_CPU, cpu), (resource.RLIMIT_FSIZE, fsize), (resource.RLIMIT_CORE, 0), (resource.RLIMIT_NOFILE, 128), (resource.RLIMIT_NPROC, procs)) + (((resource.RLIMIT_AS, mem),) if mem else ()):
            h = resource.getrlimit(r)[1]
            v = v if h == resource.RLIM_INFINITY else min(v, h)
            resource.setrlimit(r, (v, v))
        if _libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) or _libc.prctl(PR_SET_SECCOMP, 2, ctypes.byref(_FP), 0, 0):
            os._exit(126)
    return f


def run(cmd: list[str], files: dict[str, str], stdin: str = "", *, seconds=10.0, mem=512 << 20, procs=64, out_limit=256 << 10, env=None, cwd=None) -> dict:
    """cmd 의 {dir} 은 임시 폴더로 바뀐다. 끝나면 프로세스 묶음을 모두 끝내고 폴더를 지운다."""
    d = cwd or tempfile.mkdtemp(prefix="run-")
    t0 = time.monotonic()
    try:
        for n, s in files.items():
            if "/" in n or n.startswith("."):
                raise ValueError("잘못된 파일 이름")
            with open(os.path.join(d, n), "w") as f:
                f.write(s)
        p = subprocess.Popen([c.replace("{dir}", d) for c in cmd], cwd=d, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, close_fds=True,
                             env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": d, "TMPDIR": d, "LANG": "C.UTF-8", **(env or {})}, preexec_fn=_child(mem, int(seconds) + 1, procs, 64 << 20))
        bufs, over = {"o": b"", "e": b""}, threading.Event()

        def kill():
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass

        def pump(s, k):
            while chunk := s.read1(65536):
                if len(bufs[k]) + len(chunk) > out_limit:
                    bufs[k] += chunk[:out_limit - len(bufs[k])]
                    over.set()
                    kill()
                    return
                bufs[k] += chunk

        def feed():
            try:
                p.stdin.write(stdin.encode())
                p.stdin.close()
            except (BrokenPipeError, OSError):
                pass
        ts = [threading.Thread(target=pump, args=a, daemon=True) for a in ((p.stdout, "o"), (p.stderr, "e"))] + [threading.Thread(target=feed, daemon=True)]
        for t in ts:
            t.start()
        timeout = False
        try:
            p.wait(seconds)
        except subprocess.TimeoutExpired:
            timeout = True
        kill()
        p.wait()
        for t in ts:
            t.join(2)
        return {"exit": p.returncode, "timeout": timeout, "output_limited": over.is_set(), "stdout": bufs["o"].decode(errors="replace"), "stderr": bufs["e"].decode(errors="replace")[-4000:], "ms": round((time.monotonic() - t0) * 1000, 1)}
    finally:
        if not cwd:
            shutil.rmtree(d, ignore_errors=True)
