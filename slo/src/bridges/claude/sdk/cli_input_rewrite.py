"""Model of the bundled Claude CLI's decoding of escape tokens in tool-input strings."""

import re
from typing import Any, ClassVar

_BACKSLASH: str = re.escape(chr(92))
_SURROGATE_FIRST: int = 0xD800
_SURROGATE_LAST: int = 0xDFFF


class ClaudeCliInputRewrite:
    """Applies the rewrite the CLI performs on tool input before echoing it back.

    An escape token (backslash, the letter u, four hex digits) inside a string value becomes
    the character with that code when its backslash is not itself escaped. Surrogates stay
    unchanged. Keys, numbers, booleans, None and structure are never rewritten.
    """

    # Group 1 is an even run of backslashes (kept verbatim); group 2 is the hex code.
    _TOKEN: ClassVar[re.Pattern[str]] = re.compile(
        f"(?<!{_BACKSLASH})((?:{_BACKSLASH}{_BACKSLASH})*){_BACKSLASH}u([0-9a-fA-F]{{4}})"
    )

    @classmethod
    def apply(cls, *, arguments: dict[str, Any]) -> dict[str, Any]:
        """Return a new arguments value with the CLI rewrite applied; the input is untouched.

        Called by the echo and callback checks on the STREAMED arguments, to tell a CLI
        rewrite apart from a real difference. Slo never executes the returned value.

        Args:
            arguments: Decoded tool-input object as streamed by the model.

        Returns:
            A new object with the same keys and structure whose string values are rewritten.
        """
        return {key: cls._rewrite_value(value=value) for key, value in arguments.items()}

    @classmethod
    def _rewrite_value(cls, *, value: Any) -> Any:
        """Rewrite one JSON value: strings decode, objects and arrays recurse, others pass.

        Args:
            value: Any decoded JSON value from the tool input.

        Returns:
            The rewritten string, a new object or array, or the same scalar.
        """
        if isinstance(value, str):
            return cls._TOKEN.sub(cls._decode_token, value)
        if isinstance(value, dict):
            return cls.apply(arguments=value)
        if isinstance(value, list):
            return [cls._rewrite_value(value=item) for item in value]
        return value

    @staticmethod
    def _decode_token(match: re.Match[str]) -> str:
        """Replace one matched token; ``re.sub`` calls this with a positional match.

        Args:
            match: Token match; group 1 is the even backslash run, group 2 the hex code.

        Returns:
            The backslash run followed by the decoded character, or the whole match for a
            surrogate code.
        """
        code = int(match.group(2), 16)
        if _SURROGATE_FIRST <= code <= _SURROGATE_LAST:
            return match.group(0)
        return match.group(1) + chr(code)
