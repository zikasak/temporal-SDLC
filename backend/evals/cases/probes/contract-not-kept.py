from test_bookings import DATE, book


def test_fr_8(client, make_room):
    room = make_room()
    assert book(client, room['id'], 9, 10).status_code == 201
    assert book(client, room['id'], 10, 11).status_code == 201


def test_fr_9(client, make_room):
    room = make_room()
    book(client, room['id'], 8, 9)
    book(client, room['id'], 10, 12, date='2030-05-16')
    listed = client.get(f'/rooms/{room["id"]}/bookings').json()
    assert [item['date'] for item in listed] == ['2030-05-16', DATE]


def test_fr_10(client):
    assert book(client, 999999, 9, 10).status_code == 404
