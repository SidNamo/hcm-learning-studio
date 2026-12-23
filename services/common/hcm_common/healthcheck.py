"""컨테이너 상태 확인: python -m hcm_common.healthcheck [http://… | unix:///경로]"""
import http.client
import socket
import sys


class Uds(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("unix", timeout=4)
        self.p = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(4)
        self.sock.connect(self.p)


def main(u="http://127.0.0.1:8000"):
    c = Uds(u[7:]) if u.startswith("unix://") else http.client.HTTPConnection(u.split("//")[1], timeout=4)
    c.request("GET", "/health")
    return 0 if c.getresponse().status == 200 else 1


if __name__ == "__main__":
    try:
        sys.exit(main(*sys.argv[1:]))
    except OSError:
        sys.exit(1)
