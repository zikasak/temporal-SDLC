"""The rooms booking service's HTTP API."""
import re

from fastapi import FastAPI, HTTPException, Response
from pydantic import BaseModel, Field, field_validator

from rooms.notify import LogNotifier, Notifier
from rooms.store import Conflict, Store, UnknownBooking, UnknownRoom

DATE = re.compile(r'\d{4}-\d{2}-\d{2}')


class RoomIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    capacity: int = Field(ge=1)


class RoomOut(BaseModel):
    id: int
    name: str
    capacity: int


class BookingIn(BaseModel):
    date: str
    start_hour: int = Field(ge=0, le=24)
    end_hour: int = Field(ge=0, le=24)

    @field_validator('date')
    @classmethod
    def valid_date(cls, value: str) -> str:
        if not DATE.fullmatch(value):
            raise ValueError('date must be YYYY-MM-DD')
        return value


class BookingOut(BaseModel):
    id: int
    room_id: int
    date: str
    start_hour: int
    end_hour: int


def create_app(store: Store | None = None, notifier: Notifier | None = None) -> FastAPI:
    store = store or Store()
    notifier = notifier or LogNotifier()
    app = FastAPI(title='Rooms')

    @app.post('/rooms', status_code=201, response_model=RoomOut)
    def create_room(body: RoomIn):
        room = store.add_room(body.name, body.capacity)
        notifier.room_created(room)
        return room

    @app.get('/rooms', response_model=list[RoomOut])
    def list_rooms():
        return store.list_rooms()

    @app.get('/rooms/{room_id}', response_model=RoomOut)
    def get_room(room_id: int):
        try:
            return store.room(room_id)
        except UnknownRoom:
            raise HTTPException(404, 'Unknown room')

    @app.post('/rooms/{room_id}/bookings', status_code=201, response_model=BookingOut)
    def book_room(room_id: int, body: BookingIn):
        if body.start_hour >= body.end_hour:
            raise HTTPException(422, 'start_hour must be before end_hour')
        try:
            return store.book(room_id, body.date, body.start_hour, body.end_hour)
        except UnknownRoom:
            raise HTTPException(404, 'Unknown room')
        except Conflict as exc:
            raise HTTPException(409, str(exc))

    @app.get('/rooms/{room_id}/bookings', response_model=list[BookingOut])
    def room_bookings(room_id: int):
        try:
            return store.room_bookings(room_id)
        except UnknownRoom:
            raise HTTPException(404, 'Unknown room')

    @app.delete('/bookings/{booking_id}', status_code=204)
    def cancel_booking(booking_id: int):
        try:
            store.cancel(booking_id)
        except UnknownBooking:
            raise HTTPException(404, 'Unknown booking')
        return Response(status_code=204)

    return app


app = create_app()
