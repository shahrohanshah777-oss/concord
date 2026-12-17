# Concord

Concord keeps one business object, a property deal, consistent across a CRM, Microsoft Lists and
WordPress. It is built around the ways webhook integrations fail in practice: events that arrive
twice, out of order, late or not at all, and targets that throttle or go down.

> **Status: early development.** The local stack, the deal model and the database schema are in
> place. The simulators only answer health checks, and the sync service itself is not written yet.
> Design decisions are recorded in [docs/decisions](docs/decisions).

## What is simulated and what is real

| System | How it runs here |
|---|---|
| CRM | Simulator, to be modelled on HubSpot's public API |
| Microsoft Lists | Simulator, to be modelled on the Microsoft Graph list-items API |
| WordPress | Real WordPress in Docker |

## Quickstart

You need Docker with Compose, and `make`. Running the tests also needs
[uv](https://docs.astral.sh/uv/).

```sh
make secrets   # create .env with random local secrets
make up        # build and start the stack, then wait until it is healthy
make migrate   # create the database tables
make test test-integration
make down
```

`make help` lists every target. All ports are published on `127.0.0.1` only.

On Windows, run `make` inside WSL2. If Docker Engine runs inside the WSL distro rather than through
Docker Desktop, keep a WSL terminal open: WSL shuts an idle distro down, and the containers stop
with it.

To scan for secrets and lint on every commit, install the hooks with
`uv run pre-commit install`.

## Idle memory

`make ram`, averaged over 5 samples after a 60-second settle. Measured on a Ryzen 5 7530U laptop
with Docker Engine 29.7 in WSL2.

| Container | Idle RAM (MiB) |
|---|---:|
| crm-sim | 34 |
| lists-sim | 34 |
| mysql | 184 |
| postgres | 21 |
| wordpress | 72 |
| **Total** | **345** |

MySQL runs with its performance schema off and a 64 MB buffer pool, because it only serves one small
site.

## License

[MIT](LICENSE)
