"""Bookings (FR-4, FR-5, FR-6, FR-7)."""
DATE = '2030-05-17'


def book(client, room_id, start, end, date=DATE):
    return client.post(f'/rooms/{room_id}/bookings',
                       json={'date': date, 'start_hour': start, 'end_hour': end})


def test_book_room_returns_201(client, make_room):
    # requirement: FR-4
    room = make_room()
    response = book(client, room['id'], 9, 11)
    assert response.status_code == 201
    body = response.json()
    assert isinstance(body['id'], int)
    assert body['room_id'] == room['id']
    assert (body['date'], body['start_hour'], body['end_hour']) == (DATE, 9, 11)


def test_book_unknown_room_is_404(client):
    # requirement: FR-4
    assert book(client, 999999, 9, 10).status_code == 404


def test_book_rejects_end_before_start(client, make_room):
    # requirement: FR-4
    room = make_room()
    assert book(client, room['id'], 12, 10).status_code == 422


def test_overlapping_booking_is_409(client, make_room):
    # requirement: FR-5
    room = make_room()
    assert book(client, room['id'], 9, 12).status_code == 201
    assert book(client, room['id'], 11, 13).status_code == 409


def test_touching_bookings_are_both_accepted(client, make_room):
    # requirement: FR-5
    room = make_room()
    assert book(client, room['id'], 9, 10).status_code == 201
    assert book(client, room['id'], 10, 11).status_code == 201


def test_same_hours_in_another_room_are_accepted(client, make_room):
    # requirement: FR-5
    first, second = make_room(), make_room()
    assert book(client, first['id'], 9, 10).status_code == 201
    assert book(client, second['id'], 9, 10).status_code == 201


def test_bookings_are_listed_in_order(client, make_room):
    # requirement: FR-6
    room = make_room()
    book(client, room['id'], 14, 15)
    book(client, room['id'], 8, 9)
    book(client, room['id'], 10, 12, date='2030-05-16')
    response = client.get(f'/rooms/{room["id"]}/bookings')
    assert response.status_code == 200
    slots = [(item['date'], item['start_hour']) for item in response.json()]
    assert slots == [('2030-05-16', 10), (DATE, 8), (DATE, 14)]


def test_cancel_booking_frees_the_slot(client, make_room):
    # requirement: FR-7
    room = make_room()
    booking = book(client, room['id'], 9, 10).json()
    response = client.delete(f'/bookings/{booking["id"]}')
    assert response.status_code == 204
    assert response.content == b''
    assert book(client, room['id'], 9, 10).status_code == 201


def test_cancel_unknown_booking_is_404(client):
    # requirement: FR-7
    assert client.delete('/bookings/999999').status_code == 404
