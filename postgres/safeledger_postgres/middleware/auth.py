from dataclasses import dataclass
from uuid import UUID


@dataclass(frozen=True)
class Actor:
    user_id: str
    scopes: frozenset[str]

    def __post_init__(self):
        if str(UUID(self.user_id)) != self.user_id:
            raise ValueError("Expected a canonical user UUID")
        if not isinstance(self.scopes, frozenset):
            raise TypeError("Supply immutable scopes")

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes or "admin" in self.scopes


CurrentUser = Actor
