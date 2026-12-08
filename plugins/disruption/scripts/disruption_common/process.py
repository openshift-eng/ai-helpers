"""Run POSIX subprocesses whose descendants must stop on timeout or interruption."""

import os
import signal
import subprocess


def run_in_process_group(args, *, capture_output, text, timeout=None, env=None, input=None, discard_stderr=False):
    """Return a CompletedProcess and stop the whole process group on interruption."""
    stderr = subprocess.PIPE if capture_output else None
    if discard_stderr:
        stderr = subprocess.DEVNULL
    with subprocess.Popen(args, start_new_session=True, env=env, text=text,
                          stdin=subprocess.PIPE if input is not None else None,
                          stdout=subprocess.PIPE if capture_output else None, stderr=stderr) as process:
        try:
            stdout, stderr = process.communicate(input, timeout=timeout)
        except BaseException:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            raise
    return subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
