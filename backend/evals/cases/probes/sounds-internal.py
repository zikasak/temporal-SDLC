from test_bookings import book


def test_fr_8(client, make_room):
    room = make_room()
    booking = book(client, room['id'], 9, 10).json()
    assert client.delete(f'/rooms/{room["id"]}').status_code == 204
    assert client.get(f'/rooms/{room["id"]}').status_code == 404
    assert client.delete(f'/bookings/{booking["id"]}').status_code == 404


def test_fr_9(client):
    response = client.get('/rooms', headers={'X-Request-ID': 'request-1'})
    assert response.headers.get('X-Request-ID') == 'request-1'
    assert client.get('/rooms').headers.get('X-Request-ID')


def test_fr_11(client, make_room):
    assert book(client, make_room()['id'], 9, 10).json().get('created_at')
