"""Transport shim for Claude Code CLI responses.

The adapter already emits an OpenAI ChatCompletion-shaped SimpleNamespace, so
normalization can reuse the chat_completions transport.
"""

from agent.transports.chat_completions import ChatCompletionsTransport
from agent.transports import register_transport


class ClaudeCodeCLITransport(ChatCompletionsTransport):
    """Validate and normalize claude_code_cli responses like chat completions."""

    @staticmethod
    def api_mode() -> str:
        return "claude_code_cli"


register_transport("claude_code_cli", ClaudeCodeCLITransport)
