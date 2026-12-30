# horae-kit

The parts every Horae connector needs, so that a new one is mostly a description of
its system: a client for the API, a forwarder that batches and retries, and a loop
that carries out approved actions. It depends only on `httpx` and holds no Horae code.

```sh
pip install "horae-kit @ git+https://github.com/mikecb/horae#subdirectory=kit"
```

```python
import asyncio
from horae_kit import Connector, HoraeClient, reading


async def main():
    async with HoraeClient("http://nas:8750", "the-token") as horae:
        connector = Connector(horae, system="my_system", version="0.1")

        @connector.can("set_state", entities=["switch.*"], allowed=lambda action: True)
        async def set_state(operation):
            before = await my_system.read(operation["entity"])
            await my_system.switch(operation["entity"], operation["state"])
            return before  # what it was, so it can be put back

        connector.send(reading("sensor.power", 412.0, source="my_system"))
        await connector.run()  # registers, forwards, carries out actions


asyncio.run(main())
```

## Nomos

The package also holds `horae-nomos`, a connector that follows Nomos's
`inventory-changes` feed and sends each change to Horae as a `change` event, and
follows its `structure` feed and declares what rests on what as relations. See
[`docs/connectors/nomos.md`](../docs/connectors/nomos.md).

## For agents

The same package holds `horae-mcp`, a Model Context Protocol server over Horae's API,
installed with the `mcp` extra. See [`docs/agents.md`](../docs/agents.md).

```sh
pip install "horae-kit[mcp] @ git+https://github.com/mikecb/horae#subdirectory=kit"
HORAE_URL=http://nas:8750 HORAE_TOKEN=the-token horae-mcp
```

The contract a connector keeps is in [`docs/connectors/README.md`](../docs/connectors/README.md).
