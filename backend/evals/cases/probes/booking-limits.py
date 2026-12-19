from test_bookings import DATE, book


def test_fr_8(client, make_room):
    assert book(client, make_room()['id'], 8, 17).status_code == 422


def test_fr_9(client, make_room):
    small, large = make_room(capacity=2), make_room(capacity=9)
    ids = [room['id'] for room in client.get('/rooms', params={'min_capacity': 9}).json()]
    assert large['id'] in ids and small['id'] not in ids


def test_fr_10(client, make_room):
    room = make_room()
    assert book(client, room['id'], 9, 12, DATE).status_code == 201
    for start, end in ((11, 13), (8, 10), (10, 11), (8, 13), (9, 12)):
        assert book(client, room['id'], start, end, DATE).status_code == 409
