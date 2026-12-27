import os
import sys


DEFAULT_MODE = "agent"


def _parse_args(args: list[str]) -> tuple[str, str]:
    usage = "usage: python3 main.py [cli|settings|setting|api|worker]"
    if not args:
        return "desktop", DEFAULT_MODE
    if args == ["cli"]:
        return "cli", DEFAULT_MODE
    if args in (["settings"], ["setting"]):
        return "setting", DEFAULT_MODE
    if args == ["api"]:
        return "api", DEFAULT_MODE
    if args == ["worker"]:
        return "worker", DEFAULT_MODE
    raise SystemExit(usage)


def main():
    name, mode = _parse_args(sys.argv[1:])

    if name == "desktop":
        from application.launcher import run

        raise SystemExit(run())

    if name == "api":
        from application.launcher import API_INIT_FD

        init_fd = os.environ.pop(API_INIT_FD, None)

    from dotenv import load_dotenv

    load_dotenv()
    if os.environ.get("SUTO_MCP_CONFIG"):
        print("MCP stdio servers are trusted local executables running with your user permissions.",
              file=sys.stderr)
    if name == "cli":
        from interfaces.cli import run
    elif name == "setting":
        from interfaces.web import run
    elif name == "worker":
        from application.worker import run
    else:
        from interfaces.api import run

        if init_fd is not None:
            run(mode, init_fd=int(init_fd))
            return
    run(mode)


if __name__ == "__main__":
    main()
