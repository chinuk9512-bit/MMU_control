"""Console-like terminal widget for command input and output."""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QMimeData, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QKeyEvent,
    QKeySequence,
    QTextCharFormat,
    QTextCursor,
)
from PySide6.QtWidgets import QApplication, QPlainTextEdit

from mmu_control.core.terminal_sequences import TerminalStreamFilter, TerminalStyle, TerminalText
from mmu_control.ui.theme import TERMINAL_BACKGROUND, TERMINAL_FOREGROUND


@dataclass(frozen=True)
class _LiveCursorState:
    """Cursor anchor and position relative to the editable command buffer."""

    anchor: int
    position: int


@dataclass(frozen=True)
class _ScrollState:
    """Scrollbar position captured before terminal output changes the document."""

    value: int
    maximum: int
    at_bottom: bool


class TerminalWidget(QPlainTextEdit):
    """Single-pane terminal widget that keeps the prompt and output together."""

    commandSubmitted = Signal(str)
    rawInput = Signal(str)
    pathCompletionRequested = Signal(str, int)

    def __init__(self, prompt: str = "$ ") -> None:
        super().__init__()
        self._prompt = prompt
        self._buffer = ""
        self._history: list[str] = []
        self._history_index = 0
        self._interactive_mode = False
        self.path_completion_enabled = False
        self._backspace_sequence = "\x7f"
        self._stream_filter = TerminalStreamFilter()
        self.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.setUndoRedoEnabled(False)
        self.setMaximumBlockCount(10_000)
        terminal_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        terminal_font.setWeight(QFont.Weight.Bold)
        self.setFont(terminal_font)
        self.setStyleSheet(
            f"QPlainTextEdit {{ background-color: {TERMINAL_BACKGROUND.name()}; "
            f"color: {TERMINAL_FOREGROUND.name()}; selection-background-color: #355f87; }}"
        )
        self.setPlainText(self._prompt)
        self._move_cursor_to_end()

    def set_prompt(self, prompt: str) -> None:
        """Change the prompt text shown before the editable command line."""
        cursor_state = self._capture_live_cursor()
        cursor = self._remove_live_input()
        self._prompt = prompt
        self._insert_live_input(cursor)
        self._restore_live_cursor(cursor_state)

    def set_interactive_mode(self, enabled: bool) -> None:
        """Switch between line editing and immediate remote key input."""
        if self._interactive_mode == enabled:
            return
        if enabled and self._buffer:
            self._replace_buffer("")
        self._interactive_mode = enabled

    @property
    def is_interactive_mode(self) -> bool:
        """Return whether key presses are sent immediately."""
        return self._interactive_mode

    def set_backspace_sequence(self, sequence: str) -> None:
        """Set the bytes sent for Backspace in interactive mode."""
        self._backspace_sequence = sequence

    def write_output(self, text: str) -> None:
        """Append command output above the live prompt."""
        if not text:
            return
        fragments = TerminalStreamFilter().feed_styled(text)
        if not fragments:
            return
        scroll_state = self._capture_scroll_state()
        cursor_state = self._capture_live_cursor()
        cursor = self._remove_live_input()
        if cursor.position() and str(self.document().characterAt(cursor.position() - 1)) != "\n":
            cursor.insertText("\n")
        self._insert_terminal_fragments(cursor, fragments)
        if not text.endswith("\n"):
            cursor.insertText("\n")
        self._insert_live_input(cursor, ensure_visible=False)
        self._restore_live_cursor(cursor_state, ensure_visible=False)
        self._restore_scroll_state(scroll_state)

    def write_stream(self, text: str) -> None:
        """Append raw shell output without forcing a trailing newline."""
        if not text:
            return
        fragments = self._stream_filter.feed_styled(text)
        if not fragments:
            return
        scroll_state = self._capture_scroll_state()
        cursor_state = self._capture_live_cursor()
        cursor = self._remove_live_input()
        overwrite_from_carriage_return = False
        for fragment in fragments:
            cursor.setCharFormat(self._text_format(fragment.style))
            overwrite_from_carriage_return = self._insert_terminal_stream_text(
                cursor, fragment.text, overwrite_from_carriage_return
            )
        self._insert_live_input(cursor, ensure_visible=False)
        self._restore_live_cursor(cursor_state, ensure_visible=False)
        self._restore_scroll_state(scroll_state)

    def _insert_terminal_fragments(
        self, cursor: QTextCursor, fragments: list[TerminalText]
    ) -> None:
        """Insert parsed terminal fragments with their requested formatting."""
        for fragment in fragments:
            cursor.insertText(fragment.text, self._text_format(fragment.style))

    def _text_format(self, style: TerminalStyle) -> QTextCharFormat:
        """Convert terminal display attributes into a Qt character format."""
        text_format = QTextCharFormat()
        text_format.setForeground(
            QColor(*style.foreground) if style.foreground else TERMINAL_FOREGROUND
        )
        text_format.setBackground(
            QColor(*style.background) if style.background else TERMINAL_BACKGROUND
        )
        # Keep every terminal character bold, including output without an ANSI
        # bold sequence. Other ANSI attributes still apply independently.
        text_format.setFontWeight(QFont.Weight.Bold)
        if style.dim:
            foreground = text_format.foreground().color()
            foreground.setAlpha(150)
            text_format.setForeground(foreground)
        return text_format

    def _insert_terminal_stream_text(
        self,
        cursor: QTextCursor,
        text: str,
        overwrite_from_carriage_return: bool = False,
    ) -> bool:
        """Render printable stream text plus simple terminal erase characters."""
        normalized_text = text.replace("\r\n", "\n")
        index = 0
        while index < len(normalized_text):
            character = normalized_text[index]
            if character == "\r":
                # A bare CR returns to column zero; it is commonly used for
                # progress lines and must not create a new terminal line.
                cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
                overwrite_from_carriage_return = True
                index += 1
                continue
            if character == "\b":
                if cursor.position() > 0:
                    cursor.deletePreviousChar()
                index += 1
                continue
            if character == "\n":
                cursor.insertText("\n")
                overwrite_from_carriage_return = False
                index += 1
                continue
            next_control = index
            while (
                next_control < len(normalized_text)
                and normalized_text[next_control] not in "\r\b\n"
            ):
                next_control += 1
            printable_text = normalized_text[index:next_control]
            if (
                overwrite_from_carriage_return
                and cursor.positionInBlock() < cursor.block().length() - 1
            ):
                available = cursor.block().length() - 1 - cursor.positionInBlock()
                overwrite_length = min(len(printable_text), available)
                if overwrite_length:
                    cursor.movePosition(
                        QTextCursor.MoveOperation.Right,
                        QTextCursor.MoveMode.KeepAnchor,
                        overwrite_length,
                    )
                    cursor.insertText(printable_text[:overwrite_length])
                printable_text = printable_text[overwrite_length:]
            if printable_text:
                cursor.insertText(printable_text)
            index = next_control
        return overwrite_from_carriage_return

    def clear_terminal(self, *, clear_history: bool = False) -> None:
        """Clear the display, preserving history unless explicitly resetting a session."""
        self._buffer = ""
        if clear_history:
            self._history.clear()
        self._history_index = len(self._history)
        self._stream_filter.reset()
        self.setPlainText(self._prompt)
        self._move_cursor_to_end()

    def keyPressEvent(self, event: QKeyEvent) -> None:  # noqa: N802
        """Handle terminal input like a command prompt."""
        key = event.key()

        if (
            event.matches(QKeySequence.StandardKey.Copy)
            and self.textCursor().hasSelection()
        ):
            self.copy()
            return

        if event.matches(QKeySequence.StandardKey.Paste):
            self._paste_text(self._clipboard_text())
            return

        if (
            key == Qt.Key.Key_C
            and event.modifiers() & Qt.KeyboardModifier.ControlModifier
        ):
            self.rawInput.emit("\x03")
            if self._buffer:
                self._replace_buffer("")
            return

        if self._interactive_mode:
            raw_input = self._interactive_key(event)
            if raw_input:
                if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
                    self._scroll_to_bottom()
                self.rawInput.emit(raw_input)
            return

        if key == Qt.Key.Key_Tab and self.path_completion_enabled:
            self.pathCompletionRequested.emit(self._buffer, self._buffer_cursor_index())
            return

        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            self._submit_buffer()
            return

        if key == Qt.Key.Key_Backspace:
            index = self._buffer_cursor_index()
            if index > 0:
                self._replace_buffer(
                    f"{self._buffer[: index - 1]}{self._buffer[index:]}",
                    index - 1,
                )
            else:
                self._set_cursor_at_buffer_index(0)
            return

        if key == Qt.Key.Key_Delete:
            index = self._buffer_cursor_index()
            if index < len(self._buffer):
                self._replace_buffer(
                    f"{self._buffer[:index]}{self._buffer[index + 1:]}",
                    index,
                )
            else:
                self._set_cursor_at_buffer_index(len(self._buffer))
            return

        if key == Qt.Key.Key_Left:
            self._set_cursor_at_buffer_index(self._buffer_cursor_index() - 1)
            return

        if key == Qt.Key.Key_Right:
            self._set_cursor_at_buffer_index(self._buffer_cursor_index() + 1)
            return

        if key == Qt.Key.Key_Home:
            self._set_cursor_at_buffer_index(0)
            return

        if key == Qt.Key.Key_End:
            self._set_cursor_at_buffer_index(len(self._buffer))
            return

        if key == Qt.Key.Key_Up:
            self._history_up()
            return

        if key == Qt.Key.Key_Down:
            self._history_down()
            return

        blocked_modifiers = (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
        )
        if event.text() and not (event.modifiers() & blocked_modifiers):
            index = self._buffer_cursor_index()
            self._replace_buffer(
                f"{self._buffer[:index]}{event.text()}{self._buffer[index:]}",
                index + len(event.text()),
            )
            return

        super().keyPressEvent(event)

    def _interactive_key(self, event: QKeyEvent) -> str:
        key = event.key()
        special_keys = {
            Qt.Key.Key_Return: "\r",
            Qt.Key.Key_Enter: "\r",
            Qt.Key.Key_Backspace: self._backspace_sequence,
            Qt.Key.Key_Tab: "\t",
            Qt.Key.Key_Escape: "\x1b",
            Qt.Key.Key_Up: "\x1b[A",
            Qt.Key.Key_Down: "\x1b[B",
            Qt.Key.Key_Right: "\x1b[C",
            Qt.Key.Key_Left: "\x1b[D",
            Qt.Key.Key_Home: "\x1b[H",
            Qt.Key.Key_End: "\x1b[F",
            Qt.Key.Key_Delete: "\x1b[3~",
            Qt.Key.Key_PageUp: "\x1b[5~",
            Qt.Key.Key_PageDown: "\x1b[6~",
        }
        if key in special_keys:
            return special_keys[key]
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if Qt.Key.Key_A <= key <= Qt.Key.Key_Z:
                return chr(key - Qt.Key.Key_A + 1)
            return ""
        text = event.text()
        if text and event.modifiers() & Qt.KeyboardModifier.AltModifier:
            return f"\x1b{text}"
        return text

    def insertFromMimeData(self, source: QMimeData) -> None:  # noqa: N802
        """Route pasted text through the terminal input buffer."""
        self._paste_text(source.text() if source.hasText() else "")

    def _clipboard_text(self) -> str:
        return QApplication.clipboard().text()

    def _paste_text(self, text: str) -> None:
        if not text:
            return
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        if self._interactive_mode:
            self.rawInput.emit(text)
            return
        lines = text.split("\n")
        for line in lines[:-1]:
            index = self._buffer_cursor_index()
            self._replace_buffer(
                f"{self._buffer[:index]}{line}{self._buffer[index:]}",
                index + len(line),
            )
            self._submit_buffer()
        if lines[-1]:
            index = self._buffer_cursor_index()
            self._replace_buffer(
                f"{self._buffer[:index]}{lines[-1]}{self._buffer[index:]}",
                index + len(lines[-1]),
            )

    def record_command(self, command: str) -> None:
        """Add a command to the session history without submitting terminal input."""
        if command:
            self._history.append(command)
        self._history_index = len(self._history)

    def _submit_buffer(self) -> None:
        command = self._buffer.rstrip("\r\n")
        self.record_command(command)
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        cursor.insertText("\n")
        self._buffer = ""
        self._insert_live_input(cursor)
        self._scroll_to_bottom()
        self.commandSubmitted.emit(command)

    def _history_up(self) -> None:
        for index in range(self._history_index - 1, -1, -1):
            command = self._history[index].rstrip("\r\n")
            if command:
                self._history_index = index
                self._replace_buffer(command)
                return

    def _history_down(self) -> None:
        if not self._history:
            return
        while self._history_index < len(self._history) - 1:
            self._history_index += 1
            command = self._history[self._history_index].rstrip("\r\n")
            if command:
                self._replace_buffer(command)
                return
        self._history_index = len(self._history)
        self._replace_buffer("")

    def refresh_display(self) -> None:
        """Keep the cursor at the live command line."""
        self._move_cursor_to_end()

    def apply_path_completion(
        self, line: str, cursor: int, start: int, replacement: str
    ) -> bool:
        """Apply a result only if the original input and cursor still match."""
        if (
            self._interactive_mode or not self.path_completion_enabled
            or self._buffer != line or self._buffer_cursor_index() != cursor
        ):
            return False
        updated = line[:start] + replacement + line[cursor:]
        if updated != line:
            self._replace_buffer(updated, start + len(replacement))
        return True

    def _replace_buffer(self, buffer: str, cursor_index: int | None = None) -> None:
        cursor = self._remove_live_input()
        self._buffer = buffer
        self._insert_live_input(cursor)
        if cursor_index is not None:
            self._set_cursor_at_buffer_index(cursor_index)

    def _remove_live_input(self) -> QTextCursor:
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        tail_length = len(self._prompt) + len(self._buffer)
        if tail_length:
            cursor.movePosition(
                QTextCursor.MoveOperation.Left,
                QTextCursor.MoveMode.KeepAnchor,
                tail_length,
            )
            cursor.removeSelectedText()
        return cursor

    def _insert_live_input(
        self, cursor: QTextCursor, *, ensure_visible: bool = True
    ) -> None:
        cursor.insertText(f"{self._prompt}{self._buffer}", self._text_format(TerminalStyle()))
        self.setTextCursor(cursor)
        if ensure_visible:
            self.ensureCursorVisible()

    def _buffer_cursor_index(self) -> int:
        """Return the current cursor location relative to the editable buffer."""
        return self._live_buffer_index(self.textCursor().position())

    def _live_buffer_index(self, document_position: int) -> int:
        """Convert a document position to a clamped live-buffer index."""
        text_length = len(self.toPlainText())
        live_length = len(self._prompt) + len(self._buffer)
        command_start = max(0, text_length - live_length + len(self._prompt))
        index = document_position - command_start
        return max(0, min(len(self._buffer), index))

    def _capture_live_cursor(self) -> _LiveCursorState:
        """Capture the cursor and selection relative to the live input."""
        cursor = self.textCursor()
        return _LiveCursorState(
            anchor=self._live_buffer_index(cursor.anchor()),
            position=self._live_buffer_index(cursor.position()),
        )

    def _restore_live_cursor(
        self, state: _LiveCursorState, *, ensure_visible: bool = True
    ) -> None:
        """Restore a cursor and selection captured from the live input."""
        text_length = len(self.toPlainText())
        live_length = len(self._prompt) + len(self._buffer)
        command_start = max(0, text_length - live_length + len(self._prompt))
        anchor = max(0, min(len(self._buffer), state.anchor))
        position = max(0, min(len(self._buffer), state.position))
        cursor = self.textCursor()
        cursor.setPosition(command_start + anchor)
        cursor.setPosition(
            command_start + position, QTextCursor.MoveMode.KeepAnchor
        )
        self.setTextCursor(cursor)
        if ensure_visible:
            self.ensureCursorVisible()

    def _capture_scroll_state(self) -> _ScrollState:
        """Capture whether output should follow the end and the current position."""
        scroll_bar = self.verticalScrollBar()
        bottom_threshold = max(
            scroll_bar.minimum(), scroll_bar.maximum() - scroll_bar.singleStep()
        )
        return _ScrollState(
            value=scroll_bar.value(),
            maximum=scroll_bar.maximum(),
            at_bottom=scroll_bar.value() >= bottom_threshold,
        )

    def _restore_scroll_state(self, state: _ScrollState) -> None:
        """Follow new output or preserve the user's existing viewport."""
        scroll_bar = self.verticalScrollBar()
        if state.at_bottom:
            scroll_bar.setValue(scroll_bar.maximum())
            return

        # Appending output grows the range below the viewport, so the old value
        # keeps the same content in view.  If maximumBlockCount prunes enough
        # old blocks to shrink the range, shift by that loss as well rather than
        # letting Qt merely clamp the former value at the new maximum.
        range_delta = min(0, scroll_bar.maximum() - state.maximum)
        scroll_bar.setValue(state.value + range_delta)

    def _scroll_to_bottom(self) -> None:
        """Move the terminal viewport to the latest output."""
        scroll_bar = self.verticalScrollBar()
        scroll_bar.setValue(scroll_bar.maximum())

    def _set_cursor_at_buffer_index(self, index: int) -> None:
        """Move the cursor to an index inside the editable command buffer."""
        index = max(0, min(len(self._buffer), index))
        text_length = len(self.toPlainText())
        live_length = len(self._prompt) + len(self._buffer)
        command_start = max(0, text_length - live_length + len(self._prompt))
        cursor = self.textCursor()
        cursor.setPosition(command_start + index)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()

    def _move_cursor_to_end(self) -> None:
        cursor = self.textCursor()
        cursor.movePosition(QTextCursor.MoveOperation.End)
        self.setTextCursor(cursor)
        self.ensureCursorVisible()
