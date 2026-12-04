"""The one place for the editor's file limits (114.a.4 §6.3.3).

Every limit keeps one helper request short and one frame small: the helper answers one request at a
time and Electron main times each request out 10 s after sending it (114 §2.3 rule 4, D14).
"""

from __future__ import annotations

OPEN_MAX_BYTES: int = 5_242_880
"""Largest prefix of a file the editor opens. A larger file opens read-only, cut at this size."""
EDIT_MAX_BYTES: int = 1_048_576
"""Largest file the editor may edit: one helper frame must carry a whole write (D5)."""
READ_CHUNK_MAX_BYTES: int = 786_432
"""Raw bytes per read chunk. Base64 of this is 1 MiB, well inside one 2 MiB frame."""
STAT_MAX_PATHS: int = 32
"""Paths one stat may ask about: the open tabs a change poll checks at once."""
LIST_MAX_ENTRIES: int = 2_000
"""Entries one folder listing returns."""
FILE_INDEX_MAX_PATHS: int = 15_000
"""Paths the quick-open index returns."""
FILE_INDEX_MAX_BYTES: int = 1_572_864
"""Encoded JSON size of the index's ``paths`` array, so the response stays inside one frame."""
WALK_DEADLINE_SECONDS: float = 2.0
"""A folder scan or index walk stops here and reports ``truncated``."""
WALK_CLOCK_CHECK_EVERY: int = 256
"""Entries between two deadline checks; reading the clock per entry would cost more than the walk."""
BINARY_SNIFF_BYTES: int = 8_192
"""A NUL byte in this prefix marks a file binary."""
LINE_ENDING_SNIFF_BYTES: int = 65_536
"""Prefix in which the line-ending style is detected."""
PATH_MAX_CHARS: int = 4_096
"""Longest path the editor accepts."""
VERSION_CACHE_ENTRIES: int = 8
"""Files whose hash the helper remembers between chunk requests."""
GIT_SHOW_TIMEOUT_SECONDS: float = 3.0
"""``git show`` for a HEAD version is stopped here, inside the 3 s operation budget (D14, 114.a.6)."""
HEAD_TEXT_MAX_BYTES: int = EDIT_MAX_BYTES
"""Largest HEAD version sent whole: like a write, it must fit one helper frame (114.a.6)."""
WORKSPACE_OPERATION_BUDGET_SECONDS: float = 3.0
"""Longest a workspace operation may hold the serial helper (D14); main's 10 s timer starts at send."""
GIT_PREFIX_TIMEOUT_SECONDS: float = 1.0
"""``git rev-parse --show-prefix`` for the working-tree status is stopped here (114.b.E)."""
GIT_STATUS_TIMEOUT_SECONDS: float = WORKSPACE_OPERATION_BUDGET_SECONDS - GIT_PREFIX_TIMEOUT_SECONDS
"""``git status`` is stopped here, so both commands together stay inside the operation budget (114.b.E)."""
GIT_STATUS_MAX_CHANGES: int = 2_000
"""Changed files one working-tree status reports; more set ``truncated``."""
GIT_STATUS_MAX_PATH_BYTES: int = 1_572_864
"""UTF-8 bytes of reported paths, so one status answer stays inside one frame; more set ``truncated``."""
