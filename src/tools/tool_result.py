"""工具层的返回值兼容原有字符串接口，状态不依赖提示文案。"""
from typing import Literal, Optional


ToolStatus = Literal["success", "failed", "denied", "cancelled"]


class ToolResult(str):
    """状态和命令元数据留在进程内，模型和会话存档仍只接收文本。"""

    status: ToolStatus
    exit_code: Optional[int]
    stdout: str
    stderr: str

    def __new__(cls, text: str, status: ToolStatus = "success",
                *, exit_code: Optional[int] = None, stdout: str = "", stderr: str = "", logs=()):
        result = super().__new__(cls, text)
        result.status = status
        result.exit_code = exit_code
        result.stdout = stdout
        result.stderr = stderr
        result.logs = logs
        return result

    @classmethod
    def from_output(cls, output):
        return output if isinstance(output, ToolResult) else cls(str(output))

    def with_note(self, note):
        """追加工具提示和 Hook 输出时保留命令状态及两个输出流。"""
        return ToolResult(self + note, self.status, exit_code=self.exit_code,
                          stdout=self.stdout, stderr=self.stderr, logs=self.logs)


class ToolFailure(ToolResult):
    """兼容仍然通过返回文本报告参数错误和读写失败的工具。"""

    def __new__(cls, text):
        return super().__new__(cls, text, "failed")
