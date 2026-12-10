# Receipt Printer Server (Epson TM-m30 / TM-m30II)

Lightweight Python HTTP/JSON server that prints POS receipts and kicks the cash drawer on **Epson TM-m30** (`04b8:0e20`) and **Epson TM-m30II** (`04b8:0e2a`) USB printers via `python-escpos` + persistent `pyusb`.

## Starting the Server

On the POS / printer machine:

```bash
cd /home/outpost/code/printorama
# Epson TM-m30 (04b8:0e20):
python3 server.py --host 0.0.0.0 --port 8081

# Epson TM-m30II (04b8:0e2a, e.g. Cafe):
python3 server.py --host 0.0.0.0 --port 8081 --product-id 0e2a
```

To run in **Mock Mode** (prints the formatted receipt to stdout without requiring physical USB hardware):

```bash
cd /home/outpost/code/printorama
python3 server.py --host 0.0.0.0 --port 8081 --mock
```

### CLI Options & Environment Variables
- `--host` (`PRINTER_HOST`, default `0.0.0.0`)
- `--port` (`PRINTER_PORT`, default `8081`)
- `--vendor-id` (`PRINTER_VENDOR_ID`, default `04b8`)
- `--product-id` (`PRINTER_PRODUCT_ID`, default `0e20`; use `0e2a` for TM-m30II)
- `--usb-timeout-ms` (`PRINTER_USB_TIMEOUT_MS`, default `5000`)
- `--mock` (`PRINTER_MOCK=1`)

## Testing with Fake Data

With `server.py` running, execute `test_print.py`:

```bash
cd /home/outpost/code/printer
# Print a cash transaction receipt to the local printer server:
python3 test_print.py --host 127.0.0.1 --port 8081 --payment-method cash

# Print a card transaction receipt:
python3 test_print.py --host 127.0.0.1 --port 8081 --payment-method card

# Test in mock mode (without physical USB printer attached):
python3 test_print.py --host 127.0.0.1 --port 8081 --mock
```

## API Endpoints

### `GET /health`
Returns server health, configured USB device ID, connection state (`usb_connected`, endpoints, write/reconnect counters, drained Bulk-IN bytes), and mock mode status.

### `POST /reconnect`
Cleanly releases and re-opens the persistent USB handle (without a USB bus reset).

### `POST /print` (and `POST /print_slip`)
Prints a sales receipt (`type: "receipt"` or omitted) with all line items, discounts, tax rates, payment method, cash tendered/change, and MWST summary — or an internal cash slip:
- `type: "withdrawal"`: Bargeld Entnahme slip containing date, time, cash register, logged-in user, amount, and reason.
- `type: "cash_count"`: Kassensturz Differenz slip containing date, time, cash register, logged-in user, expected amount (`expected_amount`), counted amount (`counted_amount`), signed `difference`, and reason.

### `GET /open_drawer`
Sends the ESC/POS cash drawer kick pulse (`printer.cashdraw(pin)`, default `pin=2`, supports `?pin=2` or `?pin=5`).

```bash
cd /home/outpost/code/printorama
python3 test_drawer.py --host 127.0.0.1 --port 8081
```

## Running as a systemd Service

A service unit is provided at `config/systemd/printorama.service`. It reads optional machine-specific overrides from `/home/outpost/code/printorama/.env` so the same unit file works on both Empfang (`04b8:0e20`) and Cafe (`04b8:0e2a`).

1. **(Optional, e.g. Cafe)** Create `/home/outpost/code/printorama/.env` for non-default settings:
   ```env
   PRINTER_HOST=0.0.0.0
   PRINTER_PORT=8081
   PRINTER_VENDOR_ID=04b8
   PRINTER_PRODUCT_ID=0e2a
   PRINTER_USB_TIMEOUT_MS=5000
   ```
   *(Adjust `User=` / `Group=` / paths in `printorama.service` if the machine uses a different username or directory.)*

2. **Install and enable the service:**
   ```bash
   sudo cp /home/outpost/code/printorama/config/systemd/printorama.service /etc/systemd/system/printorama.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now printorama.service
   ```

3. **Check status and logs:**
   ```bash
   systemctl status printorama.service
   journalctl -u printorama.service -f
   ```

*(Remember to remove/disable any previous desktop autostart entry so two instances don't fight over port `8081` or the USB printer.)*

## Linux Host Setup (Preventing USB Stalls)

1. **udev permissions & disable USB autosuspend** (`/etc/udev/rules.d/99-escpos.rules`):

   ```udev
   SUBSYSTEM=="usb", ATTRS{idVendor}=="04b8", ATTRS{idProduct}=="0e20", MODE="0664", GROUP="dialout", TEST=="power/control", ATTR{power/control}="on"
   SUBSYSTEM=="usb", ATTRS{idVendor}=="04b8", ATTRS{idProduct}=="0e2a", MODE="0664", GROUP="dialout", TEST=="power/control", ATTR{power/control}="on"
   ```

   Reload and apply:
   ```bash
   sudo udevadm control --reload-rules && sudo udevadm trigger
   ```

2. **Avoid competing CUPS / `usblp` queues:** Ensure the Epson USB printer is not also managed by a CUPS printer queue on the same host (CUPS status polling can contend for the USB interface or enable ASB).


## Create a service
Create /home/USERNAME/code/printorama/.env:

```env
PRINTER_PRODUCT_ID=0e2a
```
The ID can be found with `lsusb` on the printer machine, e.g. `04b8:0e20` or `04b8:0e2a`

(Adjust User= / Group= / paths in the service file if the Cafe machine uses a different user or path.) -> `sudo nano ./config/systemd/printorama.service`

Install and start:
bash
sudo cp /home/outpost/code/printorama/config/systemd/printorama.service /etc/systemd/system/printorama.service
sudo systemctl daemon-reload
sudo systemctl enable --now printorama.service
