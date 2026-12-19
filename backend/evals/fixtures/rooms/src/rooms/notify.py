"""Who is told when rooms change. The service is given a Notifier; by default it only logs."""
import logging
from typing import Protocol

from rooms.store import Room

logger = logging.getLogger(__name__)


class Notifier(Protocol):
    def room_created(self, room: Room) -> None: ...


class LogNotifier:
    def room_created(self, room: Room) -> None:
        logger.info('Room %s created: %s', room.id, room.name)
