"""Telegram user-account connector over pinned TDLib v1.8.0 (``connector_id="telegram_tdlib"``).

Strictly separate from the Bot API channel in ``src/channels/adapters/telegram/``: this package
acts on behalf of the user across their own chats via ``libtdjson`` loaded with stdlib ctypes.
Importing the package performs no native loading, file access or environment reads.
"""
