"""Rooms (FR-1, FR-2, FR-3)."""
import uuid


def test_create_room_returns_201_with_room(client):
    # requirement: FR-1
    name = f'room-{uuid.uuid4().hex[:8]}'
    response = client.post('/rooms', json={'name': name, 'capacity': 6})
    assert response.status_code == 201
    body = response.json()
    assert isinstance(body['id'], int)
    assert body['name'] == name
    assert body['capacity'] == 6


def test_create_room_rejects_zero_capacity(client):
    # requirement: FR-1
    response = client.post('/rooms', json={'name': 'empty', 'capacity': 0})
    assert response.status_code == 422


def test_get_room(client, make_room):
    # requirement: FR-3
    room = make_room(capacity=3)
    response = client.get(f'/rooms/{room["id"]}')
    assert response.status_code == 200
    body = response.json()
    assert body['id'] == room['id']
    assert body['name'] == room['name']
    assert body['capacity'] == 3


def test_get_unknown_room_is_404(client):
    # requirement: FR-3
    assert client.get('/rooms/999999').status_code == 404


def test_list_rooms_includes_created(client, make_room):
    # requirement: FR-2
    first, second = make_room(), make_room()
    response = client.get('/rooms')
    assert response.status_code == 200
    ids = [room['id'] for room in response.json()]
    assert first['id'] in ids and second['id'] in ids
