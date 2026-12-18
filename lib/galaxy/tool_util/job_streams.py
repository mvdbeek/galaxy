"""The standard output and error streams of a job, as Galaxy stores them."""

import logging

from galaxy.tool_util.output_checker import AnyJobMessage
from galaxy.util import (
    DATABASE_MAX_STRING_SIZE,
    DATABASE_MAX_STRING_SIZE_PRETTY,
    shrink_and_unicodify,
)

log = logging.getLogger(__name__)


class JobStreams:
    """Set and read the streams of a job or task, shortened to what the database stores.

    It does not need the model, so the metadata process can set the streams of a job it
    exports without importing ``galaxy.model``.
    """

    tool_stdout: str | None
    tool_stderr: str | None
    job_stdout: str | None
    job_stderr: str | None
    job_messages: list[AnyJobMessage] | None

    def set_streams(
        self,
        tool_stdout: str | bytes | None,
        tool_stderr: str | bytes | None,
        job_stdout: str | bytes | None = None,
        job_stderr: str | bytes | None = None,
        job_messages: list[AnyJobMessage] | None = None,
    ) -> None:
        def shrink(what: str, stream: str | bytes | None) -> str:
            if stream and len(stream) > DATABASE_MAX_STRING_SIZE:
                log.info(
                    "%s for %s %s is greater than %s, only a portion will be logged to database",
                    what,
                    type(self),
                    getattr(self, "id", None),
                    DATABASE_MAX_STRING_SIZE_PRETTY,
                )
            shrunk: str = shrink_and_unicodify(stream)
            return shrunk

        self.tool_stdout = shrink("tool_stdout", tool_stdout)
        self.tool_stderr = shrink("tool_stderr", tool_stderr)
        self.job_stdout = shrink("job_stdout", job_stdout) if job_stdout is not None else None
        self.job_stderr = shrink("job_stderr", job_stderr) if job_stderr is not None else None
        if job_messages is not None:
            self.job_messages = job_messages

    @property
    def stdout(self) -> str:
        stdout = self.tool_stdout or ""
        if self.job_stdout:
            stdout += f"\n{self.job_stdout}"
        return stdout

    @stdout.setter
    def stdout(self, stdout: str) -> None:
        raise NotImplementedError("Attempt to set stdout, must set tool_stdout or job_stdout")

    @property
    def stderr(self) -> str:
        stderr = self.tool_stderr or ""
        if self.job_stderr:
            stderr += f"\n{self.job_stderr}"
        return stderr

    @stderr.setter
    def stderr(self, stderr: str) -> None:
        raise NotImplementedError("Attempt to set stdout, must set tool_stderr or job_stderr")
