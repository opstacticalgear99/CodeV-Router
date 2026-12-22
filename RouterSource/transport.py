import json
import os
import socket
from pathlib import Path


def ws4_command(resources, command):
    window = Path.home() / ".codetube/codev-api/window.sock"
    try:
        with socket.socket(socket.AF_UNIX) as peer:
            peer.settimeout(4)
            peer.connect(str(window))
            with peer.makefile("rb") as reader:
                route = json.loads(reader.read(16384))
        control = Path(route["socket"])
        if control.is_socket() and control.stat().st_uid == os.getuid():
            return [
                "/usr/bin/ssh",
                "-F",
                "/dev/null",
                "-S",
                str(control),
                "-o",
                "ProxyCommand=false",
                "-o",
                "BatchMode=yes",
                "-T",
                "codetube-master",
                command,
            ]
    except (OSError, ValueError, KeyError):
        pass
    return ["/bin/bash", str(resources / "connect.sh"), "files", command]
