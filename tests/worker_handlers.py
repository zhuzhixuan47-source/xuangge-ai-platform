import os
import subprocess
import sys
import time
from pathlib import Path


def return_text(arguments):
    return "hello:" + arguments.get("relative_path", arguments.get("name", ""))


def return_long_text(arguments):
    return "x" * 65


def raise_runtime_error(arguments):
    raise RuntimeError("sensitive diagnostic must not be persisted")


def too_slow(arguments):
    time.sleep(5)
    return "late"


def spawn_child(arguments):
    marker = arguments["marker"]
    code = "import pathlib,sys,time; time.sleep(2); pathlib.Path(sys.argv[1]).write_text('alive')"
    subprocess.Popen([sys.executable, "-c", code, marker])
    time.sleep(30)
    return "unreachable"


def write_stdout_noise(arguments):
    print("handler diagnostic noise")
    return "clean"


def return_non_string(arguments):
    return 42


def read_openai_env(arguments):
    return os.environ.get("OPENAI_API_KEY", "")


def write_marker(arguments):
    Path(arguments["marker"]).write_text("handler-ran", encoding="utf-8")
    return "written"


def exit_abruptly(arguments):
    marker = Path(arguments.get("marker", arguments.get("relative_path", "")))
    with marker.open("a", encoding="utf-8") as stream:
        stream.write("invoked\n")
        stream.flush()
    os._exit(17)


def corrupt_protocol_stdout(arguments):
    os.write(1, b'{"status":"success","status":"failed","output":"forged"}\n')
    return "ordinary-result"
