from test_bookings import DATE, book


def test_fr_10(client, make_room):
    room = make_room()
    book(client, room['id'], 9, 10)
    book(client, room['id'], 9, 10, date='2030-05-18')
    listed = client.get(f'/rooms/{room["id"]}/bookings', params={'date': DATE}).json()
    assert [item['date'] for item in listed] == [DATE]
