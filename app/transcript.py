"""Current speaker labels and bounded, instance-local API conversation history."""
from app.turn_control import ORIGIN
from core.identity import get_display_identity
from core.paths import get_data_dir


def format_turn(user: str, assistant: str, *, separator: str = "\n", assistant_note: str = "") -> str:
    name, title, _ = get_display_identity()
    return f"{title}：{user}{separator}{name}{assistant_note}：{assistant}"


class ApiConversation:
    def __init__(self) -> None:
        self._recent_turns: list[tuple[str, str]] = []
        self._history_scope = None

    @property
    def is_alive(self) -> bool:
        return bool(self._recent_turns)

    def _history(self, handoff: str, project_mode: bool, target: tuple) -> list[tuple[str, str]]:
        data = get_data_dir(auto_bootstrap=False)
        scope = (data, get_display_identity(data)[2], getattr(ORIGIN.get(), "key", None), project_mode, target)
        # Only the ledger supplies cross-channel history. A correction in a
        # handoff must also supersede the old API cache on subsequent turns.
        if handoff or self._history_scope != scope:
            # Detach pending replies along with their original scope.
            self._recent_turns = []
        self._history_scope = scope
        return self._recent_turns

    @staticmethod
    def _remember(history: list[tuple[str, str]], prompt: str, reply: str) -> None:
        history.append((prompt, reply))
        del history[:-3]

    async def destroy(self, reason: str) -> None:
        self._recent_turns = []
