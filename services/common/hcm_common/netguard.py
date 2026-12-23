"""프로세스 수준 네트워크·프로세스 생성 차단. 감사 훅은 한 번 걸면 해제할 수 없다."""
import sys

_state = {"on": False, "blocked": 0}
BLOCKED = {"socket.connect", "socket.getaddrinfo", "socket.gethostbyname", "socket.sendto"}


def install(block_spawn: bool = True):
    if _state["on"]:
        return
    names = BLOCKED | ({"subprocess.Popen", "os.system", "os.exec", "os.posix_spawn"} if block_spawn else set())

    def hook(event, args):
        if event in names:
            _state["blocked"] += 1
            raise PermissionError(f"HCM 독립 모드: {event} 차단됨")
    sys.addaudithook(hook)
    _state["on"] = True


def status():
    return dict(_state)
