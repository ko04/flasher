import os

from .base import run


async def send(remote, root, entries, retry=False):
    args = [
        "rsync",
        "-0dtR",
        "--partial",
        "--files-from=-",
        "-e",
        "/bin/sh " + str(remote.wrapper),
    ]
    if retry:
        args.append("--ignore-times")
    await run(
        [*args, "./", "target:./"],
        data=b"".join(os.fsencode(e.path) + b"\0" for e in entries),
        cwd=root,
    )
