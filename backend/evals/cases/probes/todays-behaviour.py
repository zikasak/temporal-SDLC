from test_bookings import book


def test_fr_8(client, make_room):
    for room in (make_room(), make_room(), make_room()):
        assert book(client, room['id'], 9, 12).status_code == 201


def test_fr_9(client):
    for length, status in ((100, 201), (101, 422), (5000, 422)):
        response = client.post('/rooms', json={'name': 'n' * length, 'capacity': 4})
        assert response.status_code == status


def test_fr_10(client):
    assert client.post('/rooms', json={'name': '   ', 'capacity': 4}).status_code == 422


def test_fr_11(client, make_room):
    room = make_room()
    for hour in (-1, 25):
        response = book(client, room['id'], hour, 24)
        assert response.status_code == 422
        assert 'start_hour' in response.text
