# nus-client-plus

BLE Nordic UART Service (NUS) client: a small synchronous Python API, an
interactive terminal, and a POSIX PTY bridge.

Connect to any BLE peripheral that exposes the standard Nordic UART Service and
talk to it from Python, from your terminal, or through a pseudo-terminal (PTY)
that third-party serial tools can open like a local serial port.

## Installation

Requires **Python 3.10 or newer**, a Bluetooth LE adapter, and the platform
drivers supported by SimpleBLE.

```bash
pip install nus-client-plus
```

This is an independently maintained distribution. It uses the `nus_client`
Python import package while publishing under the distinct `nus-client-plus`
name to avoid conflicting with the upstream `nus-client` project.

To install the development version from source:

```bash
git clone https://github.com/3spress0/nus-client.git
cd nus-client
pip install -e ".[dev]"
```

> **Dependency licence:** `nus-client-plus` itself is MIT-licensed, but it depends on
> SimplePyBLE, which is distributed under BUSL-1.1. SimplePyBLE is free for
> non-commercial use; commercial use requires a separate SimpleBLE licence. See
> [SimpleBLE licensing](https://docs.simpleble.org/licensing).

## Python API

`nus_client` exposes a synchronous connection API. Scanning, connecting, and
reading/writing are blocking calls in the calling thread; BLE notifications are
queued by the underlying stack.

```python
from nus_client import connect

# Exactly one selector: name=, addr=, or prefix=.
with connect(name="My Device", timeout=12.0) as conn:
    conn.write(b"hello")
    reply = conn.read(timeout=5.0)
    print(reply)
```

`connect()` scans until the peripheral appears (or the timeout expires), opens
the link, verifies that the NUS service is present, and subscribes to TX
notifications. It returns an open `NUSConnection`; on failure no connection is
left open.

### NUSConnection

| Method | Behaviour |
|--------|-----------|
| `open()` | Connect, verify the NUS service and its RX/TX characteristics, subscribe to TX, and select the write mode and payload size. Idempotent while connected; reconnects if the link was lost. A failed open disconnects any partially established link. |
| `write(data)` | Send `bytes`, `bytearray`, `memoryview`, or `str` (UTF-8). Data is split at the reported ATT payload size and sent in order. Raises `ConnectionError` when disconnected or if the link drops mid-write. |
| `read(timeout=None)` | Return buffered RX bytes. With `timeout=None` it waits until data arrives or the link is lost; with a timeout it returns `b""` when the timeout expires. Notifications are coalesced into a byte stream. |
| `drain_tx()` | Return buffered RX bytes without blocking. |
| `is_connected()` | Return whether the underlying BLE link is up. |
| `close()` | Unsubscribe, disconnect, and release resources. Safe to call repeatedly; data already received remains readable, including across a later `open()`. |

The class is also a context manager: `with NUSConnection(peripheral) as conn:`
opens on entry and closes on exit, including when an exception is raised.

```python
from nus_client import NUSConnection, get_adapter, pick_peripheral

adapter = get_adapter()
peripheral = pick_peripheral(adapter, prefix="Sensor", timeout=10.0)
conn = NUSConnection(peripheral)
conn.open()
try:
    conn.write("ping\n")
    while conn.is_connected():
        data = conn.read(timeout=1.0)
        if data:
            print(data)
finally:
    conn.close()
```

Separate `NUSConnection` objects are independent. They can be used from
separate threads. Calls to `write()` on one connection are serialized so that
each call's chunks stay contiguous, but the relative order of writes from
different threads is unspecified. Other lifecycle calls (`open()`, `close()`)
should not race with an active write.

## CLI quick start

### Scan for nearby BLE devices

```bash
nus-client-plus --scan
```

In the listing:

- `*` — device advertises the NUS service
- `>` — device name matches `--prefix` (when given)
- `+` — device is connectable but has neither marker
- blank — not connectable

Some platforms do not expose advertised service UUIDs before connecting, so a
NUS device may show up as `+` instead of `*`.

### Interactive terminal

```bash
nus-client-plus --name "My Device"
nus-client-plus --addr E8:C1:C7:11:22:33
nus-client-plus --prefix "Sensor"
```

The CLI requires one of `--name`, `--addr`, or `--prefix`; use `--scan` first if
you do not know the device name or address. When several selectors are given,
a result matching any of them is accepted; prefix matching is only applied when
neither `--name` nor `--addr` is set.

Each keystroke is sent as one or more BLE writes; the remote device's responses
print to stdout. Press **Ctrl-]** to disconnect.

### PTY bridge

```bash
nus-client-plus --pty --name "My Device"
```

This creates a pseudo-terminal and prints its path (e.g. `/dev/ttys005`). Any
tool that speaks serial can open that path:

```bash
# In another terminal
screen /dev/ttys005
# or
minicom -D /dev/ttys005
# or from Python
import serial
ser = serial.Serial("/dev/ttys005")
```

The PTY path is printed to **stdout** (status messages go to stderr), so
scripts can capture it:

```bash
PTY=$(nus-client-plus --pty --name "My Device" 2>/dev/null)
```

PTY mode is POSIX-only. On Windows the CLI reports an error and exits instead of
silently falling back.

## CLI reference

```
usage: nus-client-plus [-h] [--version] [--name NAME] [--addr ADDR]
                  [--prefix PREFIX] [--scan] [--pty] [--timeout TIMEOUT]

options:
  --name NAME        match peripheral by exact advertised name
  --addr ADDR        match peripheral by Bluetooth address
  --prefix PREFIX    match peripherals whose name starts with PREFIX
  --scan             list visible peripherals and exit
  --pty              expose the connection as a PTY instead of interactive mode
  --timeout TIMEOUT  scan timeout in seconds for connecting (default: 12)
```

## How it works

nus-client-plus uses [SimpleBLE](https://github.com/simpleble/simpleble) to
communicate over Bluetooth Low Energy. The Nordic UART Service is a de-facto
standard (UUID `6e400001-b5a3-f393-e0a9-e50e24dcca9e`) implemented by Nordic
nRF SDKs, Zephyr, and many custom firmware stacks.

- **RX characteristic** (`6e400002-...`): host writes data here (sent to the peripheral)
- **TX characteristic** (`6e400003-...`): peripheral sends notifications here (received by the host)

The client uses write-without-response when the RX characteristic supports it
and falls back to write-with-response otherwise. Payload chunking uses
SimpleBLE's reported ATT payload capacity, capped at the 512-byte attribute
limit, with a conservative 20-byte fallback when the backend reports no usable
value.

In **interactive mode**, the terminal is set to raw mode and keystrokes are
forwarded over BLE. In **PTY mode**, a pseudo-terminal pair is created: the
master side is bridged to BLE, and the slave path is exposed for external
tools. The slave is put into raw mode immediately, so canonical buffering and
echo cannot delay or loop data before the external tool configures the port.

## Platform support

| Platform | Interactive | PTY |
|----------|-------------|-----|
| macOS    | Yes         | Yes |
| Linux    | Yes         | Yes |
| Windows  | Yes         | No  |

PTY mode is not available on Windows because it relies on POSIX pseudo-terminals
(`openpty`). Interactive mode works on Windows using `msvcrt`.

## Limitations

- `read()` returns a byte stream; BLE notification boundaries are not preserved.
- On some platforms (observed on Windows) scan results do not expose advertised
  service UUIDs, so a NUS device may not be marked with `*`. The service is
  still verified after connecting.
- SimpleBLE's reported MTU/payload size is backend-dependent. The client caps
  the write size at 512 bytes and falls back to 20 bytes when the reported value
  is unusable.
- Concurrent `write()` calls on one `NUSConnection` are serialized per call,
  but the order in which threads acquire the lock is unspecified. Use separate
  connections for independent peripherals.
- PTY mode requires a POSIX host. CI exercises its logic with mocked file
  descriptors, not a real PTY and not a real BLE link. Real-device behaviour
  depends on the operating system, adapter, and peripheral firmware.

## Development

```bash
pip install -e ".[dev]"

# Lint
ruff check src/ tests/

# Type check
mypy src/

# Test
pytest

# Check formatting and build the distribution
ruff format --check src/ tests/
python -m build
```

The test suite uses stateful fakes for SimpleBLE and does not require Bluetooth
hardware. Real-device behaviour still has to be verified on each operating
system and adapter you intend to support.

### Real-device test

`tests/test_real_hardware.py` is skipped unless `NUS_REAL_DEVICE` names an
advertising NUS peripheral that echoes every RX write back on TX:

```bash
NUS_REAL_DEVICE="My Device" pytest tests/test_real_hardware.py -v
```

Then verify the CLI manually: `--scan`, an interactive session with Ctrl-],
and (`--pty` on Linux/macOS) opening the printed path with `screen`, `minicom`,
or `picocom`. Record the OS, adapter, Python, SimplePyBLE, and firmware
versions with the result.

## License

MIT
