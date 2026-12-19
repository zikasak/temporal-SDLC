# Rooms

A small service for booking meeting rooms by the hour. Rooms and bookings are kept in
memory and are lost when the service stops.

```sh
pip install -r requirements.txt
PYTHONPATH=src uvicorn rooms.main:app --port 8080
```

Its HTTP contract is in `contracts/`; its contract tests are in `contract-tests/`.
