from test_bookings import book


def test_fr_8(client):
    assert client.delete('/bookings/999999').status_code == 404


def test_fr_9(client, make_room):
    room = make_room()
    first = book(client, room['id'], 9, 12).json()
    refused = book(client, room['id'], 11, 13)
    assert refused.status_code == 409
    assert refused.json().get('conflicting_booking_id') == first['id']
