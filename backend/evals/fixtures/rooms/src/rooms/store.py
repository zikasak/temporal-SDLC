"""In-memory rooms and their bookings."""
import itertools
from dataclasses import dataclass, field


@dataclass
class Room:
    id: int
    name: str
    capacity: int


@dataclass
class Booking:
    id: int
    room_id: int
    date: str
    start_hour: int
    end_hour: int


class UnknownRoom(LookupError):
    pass


class UnknownBooking(LookupError):
    pass


class Conflict(Exception):
    def __init__(self, booking: Booking) -> None:
        super().__init__(f'Overlaps booking {booking.id}')
        self.booking = booking


def overlaps(start: int, end: int, other: Booking) -> bool:
    """Half-open hours: a booking that ends at the hour another starts does not overlap it."""
    return start < other.end_hour and other.start_hour < end


@dataclass
class Store:
    rooms: dict[int, Room] = field(default_factory=dict)
    bookings: dict[int, Booking] = field(default_factory=dict)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    def add_room(self, name: str, capacity: int) -> Room:
        room = Room(id=next(self._ids), name=name, capacity=capacity)
        self.rooms[room.id] = room
        return room

    def room(self, room_id: int) -> Room:
        if room_id not in self.rooms:
            raise UnknownRoom(room_id)
        return self.rooms[room_id]

    def list_rooms(self) -> list[Room]:
        return list(self.rooms.values())

    def book(self, room_id: int, date: str, start_hour: int, end_hour: int) -> Booking:
        self.room(room_id)
        for other in self.bookings.values():
            if (other.room_id == room_id and other.date == date
                    and overlaps(start_hour, end_hour, other)):
                raise Conflict(other)
        booking = Booking(id=next(self._ids), room_id=room_id, date=date,
                          start_hour=start_hour, end_hour=end_hour)
        self.bookings[booking.id] = booking
        return booking

    def room_bookings(self, room_id: int) -> list[Booking]:
        self.room(room_id)
        found = [item for item in self.bookings.values() if item.room_id == room_id]
        return sorted(found, key=lambda item: (item.date, item.start_hour))

    def cancel(self, booking_id: int) -> None:
        if booking_id not in self.bookings:
            raise UnknownBooking(booking_id)
        del self.bookings[booking_id]
