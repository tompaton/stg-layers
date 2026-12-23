"""Non-interactive user commands, separate from Git and StGit's command API."""

import asyncio
import codecs
import os
import signal
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path


async def _stop(process: asyncio.subprocess.Process) -> None:
    # The shell may exit before a child finishes or closes its output pipe.
    with suppress(ProcessLookupError):
        if os.name == "posix":
            os.killpg(process.pid, signal.SIGTERM)
            await asyncio.sleep(0.3)
            os.killpg(process.pid, signal.SIGKILL)
        elif process.returncode is None:
            # On Windows terminating cmd.exe alone can leave its children running.
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(process.pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await killer.wait()
            finally:
                if process.returncode is None:
                    process.kill()
    await process.wait()


async def run_shell(
    root: Path, command: str, write: Callable[[str], object], cancel: asyncio.Event
) -> int | None:
    """Stream combined output. Return None if cancelled."""
    process = await asyncio.create_subprocess_shell(
        command,
        cwd=root,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
        start_new_session=os.name == "posix",
    )

    async def read_output() -> int:
        assert process.stdout is not None
        decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
        while chunk := await process.stdout.read(16384):
            write(decoder.decode(chunk))
            await asyncio.sleep(0)
        if tail := decoder.decode(b"", final=True):
            write(tail)
        return await process.wait()

    reader = asyncio.create_task(read_output())
    cancelled = asyncio.create_task(cancel.wait())
    try:
        await asyncio.wait((reader, cancelled), return_when=asyncio.FIRST_COMPLETED)
        if reader.done():
            return reader.result()
        return None
    finally:
        cancelled.cancel()
        if not reader.done() or process.returncode is None:
            await _stop(process)
        reader.cancel()
        await asyncio.gather(reader, cancelled, return_exceptions=True)
