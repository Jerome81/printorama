#!/usr/bin/env python3
"""HTTP/JSON receipt printer server for Epson TM-m30 (04b8:0e20) using python-escpos."""

from __future__ import annotations

import argparse
import datetime
import errno
import json
import logging
import os
import signal
import textwrap
import threading
import time
import urllib.parse
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

try:
    from escpos.printer import Dummy
    HAS_ESCPOS = True
except ImportError:
    Dummy = None  # type: ignore[assignment]
    HAS_ESCPOS = False

try:
    import usb.core
    import usb.util
    HAS_PYUSB = True
except ImportError:
    usb = None  # type: ignore[assignment]
    HAS_PYUSB = False

logger = logging.getLogger(__name__)

DEFAULT_VENDOR_ID = 0x04B8
DEFAULT_PRODUCT_ID = 0x0E20
DEFAULT_USB_TIMEOUT_MS = 5000
DEFAULT_IN_EP = 0x82
DEFAULT_OUT_EP = 0x01
USB_WRITE_CHUNK_SIZE = 4096
USB_DRAIN_TIMEOUT_MS = 15
USB_DRAIN_MAX_PACKETS = 16
ESC_POS_DISABLE_ASB = b"\x1da\x00"  # GS a 0: disable Automatic Status Back
RECEIPT_WIDTH = 42  # Standard 80mm Font A width on Epson TM-m30 (42 columns)

STORE_HEADER_LINES = [
    "GAMEORAMA AG",
    "Luzern",
    "Sonnenbergstrasse 35d",
    "6005 Luzern",
    "www.gameorama.ch",
    "+41 41 541 76 09",
]


def to_decimal(val: Any, default: str = "0.00") -> Decimal:
    if val is None or val == "":
        return Decimal(default)
    try:
        return Decimal(str(val)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, TypeError, ValueError):
        return Decimal(default)


def fmt_chf(val: Any) -> str:
    return f"{to_decimal(val):.2f}"


def fmt_rate(val: Any) -> str:
    if val is None or val == "":
        return "0.0%"
    try:
        dec = Decimal(str(val))
        return f"{dec:.1f}%"
    except (InvalidOperation, TypeError, ValueError):
        return f"{val}%"


def format_line(left: str, right: str, width: int = RECEIPT_WIDTH) -> str:
    """Format a two-column line padded with spaces to `width` characters."""
    right_str = right.strip()
    max_left = max(1, width - len(right_str) - 1)
    left_str = left.strip()
    if len(left_str) > max_left:
        left_str = left_str[: max_left - 1] + "."
    spaces = width - len(left_str) - len(right_str)
    return f"{left_str}{' ' * max(1, spaces)}{right_str}\n"


def _extract_date_and_time(payload: dict[str, Any]) -> tuple[str, str]:
    """Return (date_str, time_str) from explicit date/time fields, timestamp, or current local time."""
    raw_date = str(payload.get("date") or "").strip()
    raw_time = str(payload.get("time") or "").strip()
    if raw_date or raw_time:
        now = datetime.datetime.now()
        return raw_date or now.strftime("%d.%m.%Y"), raw_time

    raw_ts = str(payload.get("timestamp") or "").strip()
    if raw_ts:
        if "T" in raw_ts:
            try:
                dt = datetime.datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
                if dt.tzinfo is not None:
                    dt = dt.astimezone()
                return dt.strftime("%d.%m.%Y"), dt.strftime("%H:%M")
            except ValueError:
                pass
        parts = raw_ts.split(None, 1)
        if len(parts) == 2:
            return parts[0], parts[1]
        return raw_ts, ""

    now = datetime.datetime.now()
    return now.strftime("%d.%m.%Y"), now.strftime("%H:%M")


def _wrap_text_lines(text: str, width: int = RECEIPT_WIDTH) -> list[str]:
    lines: list[str] = []
    for paragraph in text.splitlines():
        stripped = paragraph.strip()
        if not stripped:
            continue
        wrapped = textwrap.wrap(
            stripped,
            width=width,
            break_long_words=True,
            break_on_hyphens=True,
        )
        for chunk in wrapped:
            lines.append(f"{chunk}\n")
    return lines


def render_withdrawal_slip_lines(payload: dict[str, Any], width: int = RECEIPT_WIDTH) -> dict[str, Any]:
    """Build structured sections and plain-text preview for a Bargeld Entnahme slip."""
    if payload.get("amount") is None or str(payload.get("amount")).strip() == "":
        raise ValueError("Kein Betrag ('amount') in den Druckdaten enthalten")

    amount = to_decimal(payload.get("amount"))
    currency = str(payload.get("currency") or "CHF").strip()
    cash_register = str(payload.get("cash_register") or "Kasse").strip()
    user = str(payload.get("user") or payload.get("user_name") or payload.get("cashier") or "").strip()
    reason = str(payload.get("reason") or payload.get("description") or "").strip()
    title = str(payload.get("title") or "BARGELD ENTNAHME").strip()
    date_str, time_str = _extract_date_and_time(payload)

    separator = "-" * width + "\n"
    double_sep = "=" * width + "\n"
    store_name = STORE_HEADER_LINES[0]

    header_lines: list[str] = [format_line("Datum:", date_str, width)]
    if time_str:
        header_lines.append(format_line("Zeit:", time_str, width))
    header_lines.append(format_line("Kasse:", cash_register, width))
    if user:
        header_lines.append(format_line("Benutzer:", user, width))

    highlight_line = format_line(f"BETRAG {currency}", fmt_chf(amount), width)

    reason_lines: list[str] = []
    if reason:
        reason_lines.append("Grund:\n")
        reason_lines.extend(_wrap_text_lines(reason, width))

    preview = (
        f"{store_name.center(width).rstrip()}\n"
        f"{title.center(width).rstrip()}\n"
        + separator
        + "".join(header_lines)
        + separator
        + double_sep
        + highlight_line
        + double_sep
        + ("".join(reason_lines) + separator if reason_lines else "")
    )

    return {
        "is_slip": True,
        "slip_type": "withdrawal",
        "store_name": store_name,
        "title": title,
        "header_lines": header_lines,
        "detail_lines": [],
        "highlight_line": highlight_line,
        "reason_lines": reason_lines,
        "separator": separator,
        "double_sep": double_sep,
        "preview": preview,
    }


def render_cash_count_slip_lines(payload: dict[str, Any], width: int = RECEIPT_WIDTH) -> dict[str, Any]:
    """Build structured sections and plain-text preview for a Kassensturz Differenz slip."""
    raw_expected = payload.get("expected_amount")
    raw_counted = payload.get("counted_amount")
    raw_diff = payload.get("difference")

    has_expected = raw_expected is not None and str(raw_expected).strip() != ""
    has_counted = raw_counted is not None and str(raw_counted).strip() != ""
    has_diff = raw_diff is not None and str(raw_diff).strip() != ""

    expected = to_decimal(raw_expected) if has_expected else None
    counted = to_decimal(raw_counted) if has_counted else None

    if has_diff:
        difference = to_decimal(raw_diff)
    elif expected is not None and counted is not None:
        difference = (counted - expected).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    else:
        raise ValueError("Keine Differenz ('difference') in den Druckdaten enthalten")

    currency = str(payload.get("currency") or "CHF").strip()
    cash_register = str(payload.get("cash_register") or "Kasse").strip()
    user = str(payload.get("user") or payload.get("user_name") or payload.get("cashier") or "").strip()
    title = str(payload.get("title") or "KASSENSTURZ DIFFERENZ").strip()
    reason = str(payload.get("reason") or payload.get("description") or "").strip()
    if not reason:
        if difference < Decimal("0.00"):
            reason = "Kassensturz Differenz (Fehlbetrag)"
        elif difference > Decimal("0.00"):
            reason = "Kassensturz Differenz (Überschuss)"
        else:
            reason = "Kassensturz"
    date_str, time_str = _extract_date_and_time(payload)

    separator = "-" * width + "\n"
    double_sep = "=" * width + "\n"
    store_name = STORE_HEADER_LINES[0]

    header_lines: list[str] = [format_line("Datum:", date_str, width)]
    if time_str:
        header_lines.append(format_line("Zeit:", time_str, width))
    header_lines.append(format_line("Kasse:", cash_register, width))
    if user:
        header_lines.append(format_line("Benutzer:", user, width))

    detail_lines: list[str] = []
    if expected is not None:
        detail_lines.append(format_line("Soll-Bestand:", f"{currency} {fmt_chf(expected)}", width))
    if counted is not None:
        detail_lines.append(format_line("Ist-Bestand:", f"{currency} {fmt_chf(counted)}", width))

    diff_str = f"+{fmt_chf(difference)}" if difference > Decimal("0.00") else fmt_chf(difference)
    highlight_line = format_line(f"DIFFERENZ {currency}", diff_str, width)

    reason_lines: list[str] = []
    if reason:
        reason_lines.append("Grund:\n")
        reason_lines.extend(_wrap_text_lines(reason, width))

    preview = (
        f"{store_name.center(width).rstrip()}\n"
        f"{title.center(width).rstrip()}\n"
        + separator
        + "".join(header_lines)
        + separator
        + "".join(detail_lines)
        + double_sep
        + highlight_line
        + double_sep
        + ("".join(reason_lines) + separator if reason_lines else "")
    )

    return {
        "is_slip": True,
        "slip_type": "cash_count",
        "store_name": store_name,
        "title": title,
        "header_lines": header_lines,
        "detail_lines": detail_lines,
        "highlight_line": highlight_line,
        "reason_lines": reason_lines,
        "separator": separator,
        "double_sep": double_sep,
        "preview": preview,
    }


def render_document_lines(payload: dict[str, Any], width: int = RECEIPT_WIDTH) -> dict[str, Any]:
    """Dispatch between sales receipt and cash slip rendering based on payload type."""
    doc_type = str(
        payload.get("type") or payload.get("receipt_type") or payload.get("document_type") or "receipt"
    ).strip().lower()
    if doc_type in ("withdrawal", "entnahme", "cash_withdrawal", "bargeld_entnahme", "transfer"):
        return render_withdrawal_slip_lines(payload, width=width)
    if doc_type in ("cash_count", "kassensturz", "reconciliation", "cash_count_difference", "kassensturz_differenz"):
        return render_cash_count_slip_lines(payload, width=width)
    return render_receipt_lines(payload, width=width)


def render_receipt_lines(payload: dict[str, Any], width: int = RECEIPT_WIDTH) -> dict[str, Any]:
    """
    Build structured sections and plain-text preview for the receipt.
    Calculates item totals and MWST breakdown by tax rate.
    """
    currency = str(payload.get("currency") or "CHF").strip()
    cash_register = str(payload.get("cash_register") or "Kasse").strip()
    order_id = payload.get("order_id")
    order_name = str(payload.get("order_name") or "").strip()
    cashier = str(payload.get("cashier") or "").strip()
    timestamp = str(
        payload.get("timestamp")
        or datetime.datetime.now().strftime("%d.%m.%Y %H:%M")
    ).strip()
    payment_method_raw = str(payload.get("payment_method") or "").strip().lower()
    if payment_method_raw in ("card", "credit_card", "karte", "kartenzahlung"):
        payment_label = "Kartenzahlung"
        is_cash = False
    elif payment_method_raw in ("cash", "bar", "barzahlung"):
        payment_label = "Barzahlung"
        is_cash = True
    elif payment_method_raw in ("invoice", "rechnung"):
        payment_label = "Rechnung"
        is_cash = False
    else:
        payment_label = payment_method_raw.capitalize() or "Zahlung"
        is_cash = False

    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError("Keine Artikel ('items') in den Druckdaten enthalten")

    separator = "-" * width + "\n"
    double_sep = "=" * width + "\n"

    header_lines: list[str] = []
    header_lines.append(f"Datum: {timestamp}\n")
    header_lines.append(f"Kasse: {cash_register}\n")
    if order_id is not None:
        ref = f"Beleg #{order_id}"
        if order_name:
            ref += f" ({order_name})"
        header_lines.append(f"{ref}\n")
    elif order_name:
        header_lines.append(f"Bestellung: {order_name}\n")
    if cashier:
        header_lines.append(f"Bedienung: {cashier}\n")

    item_lines: list[str] = []
    col_header = format_line("Artikel", f"Total ({currency})", width)
    item_lines.append(col_header)
    item_lines.append(separator)

    # Tax breakdown accumulator: rate_decimal -> gross total (inclusive of VAT)
    tax_buckets: dict[Decimal, Decimal] = {}
    computed_subtotal_gross = Decimal("0.00")
    computed_net_sum = Decimal("0.00")
    computed_item_discount_sum = Decimal("0.00")

    for raw_item in items:
        if not isinstance(raw_item, dict):
            continue
        name = str(raw_item.get("name") or "Artikel").strip()
        variant = str(raw_item.get("variant") or "").strip()
        full_name = f"{name} ({variant})" if variant else name

        qty_raw = raw_item.get("quantity", 1)
        try:
            qty = int(qty_raw)
        except (TypeError, ValueError):
            qty = 1

        unit_price = to_decimal(raw_item.get("unit_price"), "0.00")
        gross_price = to_decimal(
            raw_item.get("gross_price"),
            str((unit_price * Decimal(qty)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)),
        )
        discount = to_decimal(raw_item.get("discount"), "0.00")

        if "total_amount" in raw_item and raw_item.get("total_amount") is not None:
            line_total = to_decimal(raw_item.get("total_amount"))
        elif "net_price" in raw_item and raw_item.get("net_price") is not None:
            line_total = to_decimal(raw_item.get("net_price"))
        else:
            line_total = gross_price - discount

        tax_rate_raw = raw_item.get("tax_code", raw_item.get("tax_rate", "0.0"))
        try:
            tax_rate = Decimal(str(tax_rate_raw if tax_rate_raw is not None else "0.0")).quantize(
                Decimal("0.1"), rounding=ROUND_HALF_UP
            )
        except (InvalidOperation, TypeError, ValueError):
            tax_rate = Decimal("0.0")

        tax_buckets[tax_rate] = tax_buckets.get(tax_rate, Decimal("0.00")) + line_total
        computed_subtotal_gross += gross_price
        computed_net_sum += line_total
        computed_item_discount_sum += discount

        # Line 1: Item name
        item_lines.append(f"{full_name[:width]}\n")
        # Line 2: Quantity x Unit Price + Tax Code on left, Line Total on right
        detail_left = f"  {qty} x {fmt_chf(unit_price)} (MWST {tax_rate:.1f}%)"
        item_lines.append(format_line(detail_left, fmt_chf(line_total), width))
        if discount > Decimal("0.00"):
            item_lines.append(format_line("  Rabatt", f"-{fmt_chf(discount)}", width))

    subtotal = to_decimal(payload.get("subtotal"), str(computed_subtotal_gross))
    total_discount = to_decimal(payload.get("total_discount", payload.get("discount")), str(computed_item_discount_sum))
    voucher_amount = to_decimal(payload.get("voucher_amount"), "0.00")
    voucher_code = str(payload.get("voucher_code") or "").strip()

    default_total = max(Decimal("0.00"), computed_net_sum - voucher_amount)
    total_amount = to_decimal(payload.get("total_amount"), str(default_total))

    summary_lines: list[str] = []
    if total_discount > Decimal("0.00") or voucher_amount > Decimal("0.00"):
        summary_lines.append(format_line("Zwischensumme", f"{currency} {fmt_chf(subtotal)}", width))
    if total_discount > Decimal("0.00"):
        summary_lines.append(format_line("Rabatt gesamt", f"-{currency} {fmt_chf(total_discount)}", width))
    if voucher_amount > Decimal("0.00"):
        voucher_label = f"Gutschein ({voucher_code})" if voucher_code else "Gutschein"
        summary_lines.append(format_line(voucher_label, f"-{currency} {fmt_chf(voucher_amount)}", width))

    total_line = format_line(f"TOTAL {currency}", fmt_chf(total_amount), width)

    payment_lines: list[str] = []
    payment_lines.append(format_line("Zahlungsart", payment_label, width))
    if is_cash:
        amount_tendered = to_decimal(payload.get("amount_tendered"), str(total_amount))
        change = to_decimal(payload.get("change"), str(max(Decimal("0.00"), amount_tendered - total_amount)))
        payment_lines.append(format_line("Gegeben", f"{currency} {fmt_chf(amount_tendered)}", width))
        payment_lines.append(format_line("Rückgeld", f"{currency} {fmt_chf(change)}", width))

    # Tax Breakdown Table
    # Adjust tax buckets proportionally if a voucher reduced the final payable total
    tax_lines: list[str] = []
    tax_lines.append("MWST-Zusammenfassung\n")
    tax_lines.append("Gameorama AG - CHE-113.653.092 MWST\n")
    tax_lines.append(f"{'Satz':<10}{'Netto':>10}{'MWST':>10}{'Brutto':>12}\n")
    tax_lines.append(separator)

    for rate in sorted(tax_buckets.keys()):
        brutto = tax_buckets[rate].quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        if rate > Decimal("0.0"):
            netto = (brutto / (Decimal("1") + (rate / Decimal("100")))).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            mwst = (brutto - netto).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            netto = brutto
            mwst = Decimal("0.00")
        rate_str = f"{rate:.1f}%"
        tax_lines.append(f"{rate_str:<10}{fmt_chf(netto):>10}{fmt_chf(mwst):>10}{fmt_chf(brutto):>12}\n")

    store_preview = "".join(f"{line.center(width).rstrip()}\n" for line in STORE_HEADER_LINES)
    preview = (
        store_preview
        + separator
        + "".join(header_lines)
        + separator
        + "".join(item_lines)
        + separator
        + "".join(summary_lines)
        + double_sep
        + total_line
        + double_sep
        + "".join(payment_lines)
        + separator
        + "".join(tax_lines)
        + separator
        + f"{'Vielen Dank für Ihren Einkauf!'.center(width).rstrip()}\n"
    )

    return {
        "store_header_lines": STORE_HEADER_LINES,
        "header_lines": header_lines,
        "item_lines": item_lines,
        "summary_lines": summary_lines,
        "total_line": total_line,
        "payment_lines": payment_lines,
        "tax_lines": tax_lines,
        "separator": separator,
        "double_sep": double_sep,
        "preview": preview,
    }


class EpsonReceiptPrinter:
    """
    Manages thread-safe printing to Epson TM-m30 / TM-m30II over persistent PyUSB.

    Why we avoid python-escpos's Usb() wrapper directly:
    - Older python-escpos (e.g. 2.0.0) calls set_configuration() + device.reset()
      on every open() with timeout=0. Opening/resetting/closing per HTTP request
      hammers the TM-m30 / TM-m30II USB controller and allows usblp/CUPS to
      re-attach between requests, which can wedge the printer's internal buffer
      into 20-30s stalls until power-cycled.
    - Keeping a persistent claimed USB handle (without calling device.reset()),
      disabling Automatic Status Back (GS a 0), draining any unread Bulk-IN
      status packets, and batching each receipt into one contiguous ESC/POS
      buffer eliminates both reset stalls and Bulk-IN FIFO backups.
    """

    def __init__(
        self,
        vendor_id: int = DEFAULT_VENDOR_ID,
        product_id: int = DEFAULT_PRODUCT_ID,
        default_mock: bool = False,
        usb_timeout_ms: int = DEFAULT_USB_TIMEOUT_MS,
        interface: int = 0,
    ) -> None:
        self.vendor_id = vendor_id
        self.product_id = product_id
        self.default_mock = default_mock
        self.usb_timeout_ms = max(500, int(usb_timeout_ms))
        self.interface = interface
        self._lock = threading.Lock()
        self._device: Any = None
        self._out_ep: int = DEFAULT_OUT_EP
        self._in_ep: int = DEFAULT_IN_EP
        self._writes_count: int = 0
        self._reconnects_count: int = 0
        self._drained_in_bytes: int = 0
        self._last_error: str | None = None

    @property
    def is_connected(self) -> bool:
        return self._device is not None

    def health_info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "status": "ok",
                "service": "printer",
                "device": f"{self.vendor_id:04x}:{self.product_id:04x}",
                "mock_mode": self.default_mock,
                "escpos_installed": HAS_ESCPOS,
                "pyusb_installed": HAS_PYUSB,
                "usb_connected": self._device is not None,
                "out_ep": f"0x{self._out_ep:02x}" if self._device is not None else None,
                "in_ep": f"0x{self._in_ep:02x}" if self._device is not None else None,
                "usb_timeout_ms": self.usb_timeout_ms,
                "usb_writes": self._writes_count,
                "usb_reconnects": self._reconnects_count,
                "drained_in_bytes": self._drained_in_bytes,
                "last_error": self._last_error,
            }

    def connect(self) -> bool:
        """Best-effort eager connect (used at startup or /reconnect)."""
        if self.default_mock:
            return False
        with self._lock:
            self._ensure_usb_connected_locked()
            return self._device is not None

    def reconnect(self) -> dict[str, Any]:
        """Force a clean close and reconnect of the USB handle."""
        with self._lock:
            self._close_usb_locked()
            if not self.default_mock:
                self._ensure_usb_connected_locked()
                self._reconnects_count += 1
            return {
                "success": True,
                "status": "reconnected",
                "device": f"{self.vendor_id:04x}:{self.product_id:04x}",
                "usb_connected": self._device is not None,
                "out_ep": f"0x{self._out_ep:02x}" if self._device is not None else None,
                "in_ep": f"0x{self._in_ep:02x}" if self._device is not None else None,
            }

    def close(self) -> None:
        """Cleanly release the persistent USB handle on server shutdown."""
        with self._lock:
            self._close_usb_locked()

    def _close_usb_locked(self) -> None:
        dev = self._device
        self._device = None
        if dev is None or not HAS_PYUSB or usb is None:
            return
        try:
            usb.util.release_interface(dev, self.interface)
        except Exception:
            pass
        try:
            usb.util.dispose_resources(dev)
        except Exception:
            pass

    @staticmethod
    def _is_usb_timeout(exc: Exception) -> bool:
        if HAS_PYUSB and usb is not None:
            timeout_cls = getattr(usb.core, "USBTimeoutError", None)
            if timeout_cls is not None and isinstance(exc, timeout_cls):
                return True
        return getattr(exc, "errno", None) in (errno.ETIMEDOUT, 110)

    def _drain_in_endpoint_locked(self, dev: Any, context: str) -> int:
        """Read and discard any queued status/ASB bytes from the Bulk-IN endpoint."""
        if self._in_ep is None or not HAS_PYUSB or usb is None:
            return 0
        total = 0
        for _ in range(USB_DRAIN_MAX_PACKETS):
            try:
                chunk = dev.read(self._in_ep, 64, timeout=USB_DRAIN_TIMEOUT_MS)
            except usb.core.USBError as exc:
                if self._is_usb_timeout(exc):
                    break
                if getattr(exc, "errno", None) in (errno.EPIPE, 32):
                    try:
                        dev.clear_halt(self._in_ep)
                    except Exception:
                        pass
                logger.debug("USB IN drain (%s) stopped on error: %s", context, exc)
                break
            except Exception as exc:
                logger.debug("USB IN drain (%s) stopped: %s", context, exc)
                break
            if not chunk:
                break
            total += len(chunk)
        if total > 0:
            self._drained_in_bytes += total
            logger.info("Drained %d unread byte(s) from USB IN endpoint 0x%02x (%s)", total, self._in_ep, context)
        return total

    def _ensure_usb_connected_locked(self) -> Any:
        if self._device is not None:
            return self._device

        if not HAS_PYUSB or usb is None:
            raise RuntimeError(
                "pyusb ist nicht installiert. Bitte installieren Sie 'python-escpos' und 'pyusb'."
            )

        t0 = time.monotonic()
        dev = usb.core.find(idVendor=self.vendor_id, idProduct=self.product_id)
        if dev is None:
            self._last_error = f"USB device {self.vendor_id:04x}:{self.product_id:04x} not found"
            raise RuntimeError(
                f"USB-Drucker {self.vendor_id:04x}:{self.product_id:04x} nicht gefunden "
                "(nicht angeschlossen oder ausgeschaltet)."
            )

        try:
            # Detach kernel driver (e.g. usblp) once if currently attached.
            try:
                if dev.is_kernel_driver_active(self.interface):
                    dev.detach_kernel_driver(self.interface)
                    logger.info("Detached kernel driver from USB interface %d", self.interface)
            except (NotImplementedError, usb.core.USBError) as exc:
                logger.debug("Kernel driver check/detach skipped: %s", exc)

            # Reuse active configuration instead of resetting an already configured device.
            cfg = None
            try:
                cfg = dev.get_active_configuration()
            except usb.core.USBError:
                cfg = None
            if cfg is None:
                dev.set_configuration()
                cfg = dev.get_active_configuration()

            intf = cfg[(self.interface, 0)]
            ep_out = usb.util.find_descriptor(
                intf,
                custom_match=lambda e: (
                    usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_OUT
                    and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK
                ),
            )
            ep_in = usb.util.find_descriptor(
                intf,
                custom_match=lambda e: (
                    usb.util.endpoint_direction(e.bEndpointAddress) == usb.util.ENDPOINT_IN
                    and usb.util.endpoint_type(e.bmAttributes) == usb.util.ENDPOINT_TYPE_BULK
                ),
            )
            self._out_ep = ep_out.bEndpointAddress if ep_out is not None else DEFAULT_OUT_EP
            self._in_ep = ep_in.bEndpointAddress if ep_in is not None else DEFAULT_IN_EP

            try:
                usb.util.claim_interface(dev, self.interface)
            except usb.core.USBError as exc:
                if getattr(exc, "errno", None) in (errno.EBUSY, 16):
                    raise RuntimeError(
                        f"USB-Drucker {self.vendor_id:04x}:{self.product_id:04x} ist belegt "
                        "(z.B. durch CUPS/usblp oder eine andere printorama-Instanz)."
                    ) from exc
                raise

            # Drain any stale status bytes and disable Automatic Status Back (GS a 0)
            # so unsolicited Bulk-IN status packets cannot fill the printer's send FIFO.
            self._drain_in_endpoint_locked(dev, "pre-init")
            try:
                dev.write(self._out_ep, ESC_POS_DISABLE_ASB, timeout=self.usb_timeout_ms)
            except usb.core.USBError as exc:
                logger.warning("Failed to send GS a 0 (disable ASB) on connect: %s", exc)
            self._drain_in_endpoint_locked(dev, "post-init")

            self._device = dev
            self._last_error = None
            elapsed_ms = (time.monotonic() - t0) * 1000.0
            logger.info(
                "Connected to USB printer %04x:%04x (out_ep=0x%02x, in_ep=0x%02x) in %.1f ms",
                self.vendor_id,
                self.product_id,
                self._out_ep,
                self._in_ep,
                elapsed_ms,
            )
            return dev
        except Exception as exc:
            self._last_error = str(exc)
            try:
                usb.util.release_interface(dev, self.interface)
            except Exception:
                pass
            try:
                usb.util.dispose_resources(dev)
            except Exception:
                pass
            raise

    def _write_all_locked(self, dev: Any, data: bytes) -> tuple[int, Exception | None]:
        total_written = 0
        view = memoryview(data)
        try:
            while total_written < len(data):
                chunk = view[total_written : total_written + USB_WRITE_CHUNK_SIZE]
                n = dev.write(self._out_ep, chunk, timeout=self.usb_timeout_ms)
                if n <= 0:
                    raise RuntimeError("USB write returned 0 bytes")
                total_written += n
        except Exception as exc:
            return total_written, exc
        return total_written, None

    def _send_usb_bytes_locked(self, data: bytes, operation: str) -> None:
        if not data:
            return
        t0 = time.monotonic()
        reused = self._device is not None
        dev = self._ensure_usb_connected_locked()

        total_written, err = self._write_all_locked(dev, data)
        if err is not None:
            # If the persistent handle went stale (e.g. printer power-cycled or cable
            # replugged) before any bytes were transmitted, reconnect cleanly and retry once.
            if reused and total_written == 0 and HAS_PYUSB and usb is not None and isinstance(err, usb.core.USBError):
                logger.warning(
                    "USB write failed during %s (%s); reconnecting and retrying once...",
                    operation,
                    err,
                )
                self._close_usb_locked()
                dev = self._ensure_usb_connected_locked()
                self._reconnects_count += 1
                total_written, retry_err = self._write_all_locked(dev, data)
                if retry_err is not None:
                    self._last_error = str(retry_err)
                    self._close_usb_locked()
                    raise retry_err
            else:
                self._last_error = str(err)
                self._close_usb_locked()
                raise err

        self._writes_count += 1
        self._last_error = None
        # Drain any unsolicited status/ASB bytes so the Bulk-IN FIFO never backs up.
        self._drain_in_endpoint_locked(dev, operation)
        elapsed_ms = (time.monotonic() - t0) * 1000.0
        logger.info(
            "USB %s sent %d byte(s) in %.1f ms (reused_handle=%s)",
            operation,
            total_written,
            elapsed_ms,
            reused,
        )

    def _build_receipt_bytes(self, rendered: dict[str, Any]) -> bytes:
        if not HAS_ESCPOS or Dummy is None:
            raise RuntimeError(
                "python-escpos ist nicht installiert. Bitte installieren Sie 'python-escpos' und 'pyusb'."
            )
        buf = Dummy()
        self._write_escpos(buf, rendered)
        return bytes(buf.output)

    def _build_drawer_bytes(self, pin: int) -> bytes:
        if not HAS_ESCPOS or Dummy is None:
            raise RuntimeError(
                "python-escpos ist nicht installiert. Bitte installieren Sie 'python-escpos' und 'pyusb'."
            )
        buf = Dummy()
        buf.cashdraw(pin)
        return bytes(buf.output)

    def print_receipt(self, payload: dict[str, Any]) -> dict[str, Any]:
        is_mock = bool(payload.get("mock") or self.default_mock)
        rendered = render_document_lines(payload)
        is_slip = bool(rendered.get("is_slip"))
        doc_label = "Beleg" if is_slip else "Quittung"

        with self._lock:
            if is_mock:
                if HAS_ESCPOS and Dummy is not None:
                    self._build_receipt_bytes(rendered)
                logger.info("Mock %s printed:\n%s", "slip" if is_slip else "receipt", rendered["preview"])
                print("\n--- MOCK RECEIPT START ---")
                print(rendered["preview"], end="")
                print("--- MOCK RECEIPT END ---\n")
                return {
                    "success": True,
                    "status": "printed",
                    "mock": True,
                    "device": f"{self.vendor_id:04x}:{self.product_id:04x}",
                    "result_message": f"{doc_label} gedruckt (Mock-Modus)",
                    "receipt_preview": rendered["preview"],
                }

            raw_bytes = self._build_receipt_bytes(rendered)
            self._send_usb_bytes_locked(raw_bytes, operation="print_slip" if is_slip else "print_receipt")

            return {
                "success": True,
                "status": "printed",
                "mock": False,
                "device": f"{self.vendor_id:04x}:{self.product_id:04x}",
                "result_message": f"{doc_label} erfolgreich gedruckt",
                "receipt_preview": rendered["preview"],
            }

    def open_drawer(self, pin: int = 2, mock: bool = False) -> dict[str, Any]:
        if pin not in (2, 5):
            raise ValueError("Ungültiger Pin für Kassenschublade (erlaubt: 2 oder 5)")

        is_mock = bool(mock or self.default_mock)
        with self._lock:
            if is_mock:
                if HAS_ESCPOS and Dummy is not None:
                    self._build_drawer_bytes(pin)
                logger.info("Mock cash drawer opened (pin=%d)", pin)
                print(f"\n--- MOCK CASH DRAWER OPENED (pin={pin}) ---\n")
                return {
                    "success": True,
                    "status": "drawer_opened",
                    "mock": True,
                    "pin": pin,
                    "device": f"{self.vendor_id:04x}:{self.product_id:04x}",
                    "result_message": f"Kassenschublade geöffnet (Mock-Modus, Pin {pin})",
                }

            raw_bytes = self._build_drawer_bytes(pin)
            self._send_usb_bytes_locked(raw_bytes, operation=f"open_drawer(pin={pin})")

            return {
                "success": True,
                "status": "drawer_opened",
                "mock": False,
                "pin": pin,
                "device": f"{self.vendor_id:04x}:{self.product_id:04x}",
                "result_message": f"Kassenschublade erfolgreich geöffnet (Pin {pin})",
            }

    @staticmethod
    def _write_slip_escpos(printer: Any, rendered: dict[str, Any]) -> None:
        printer.hw("INIT")
        store_name = rendered.get("store_name") or STORE_HEADER_LINES[0]
        title = rendered.get("title") or "BELEG"

        printer.set(align="center", bold=True, double_height=False, double_width=False)
        printer.text(f"{store_name}\n")
        printer.set(align="center", bold=True, double_height=True, double_width=False)
        printer.text(f"{title}\n")

        printer.set(align="left", bold=False, double_height=False, double_width=False)
        printer.text(rendered["separator"])

        for line in rendered["header_lines"]:
            printer.text(line)
        printer.text(rendered["separator"])

        for line in rendered.get("detail_lines") or []:
            printer.text(line)

        printer.text(rendered["double_sep"])
        printer.set(align="left", bold=True, double_height=True, double_width=False)
        printer.text(rendered["highlight_line"])
        printer.set(align="left", bold=False, double_height=False, double_width=False)
        printer.text(rendered["double_sep"])

        reason_lines = rendered.get("reason_lines") or []
        if reason_lines:
            for line in reason_lines:
                printer.text(line)
            printer.text(rendered["separator"])

        printer.text("\n\n")
        printer.cut()

    @staticmethod
    def _write_escpos(printer: Any, rendered: dict[str, Any]) -> None:
        if rendered.get("is_slip"):
            EpsonReceiptPrinter._write_slip_escpos(printer, rendered)
            return

        printer.hw("INIT")
        store_lines = rendered.get("store_header_lines") or STORE_HEADER_LINES
        if store_lines:
            printer.set(align="center", bold=True, double_height=True, double_width=False)
            printer.text(f"{store_lines[0]}\n")
            printer.set(align="center", bold=False, double_height=False, double_width=False)
            for line in store_lines[1:]:
                printer.text(f"{line}\n")

        printer.set(align="left", bold=False, double_height=False, double_width=False)
        printer.text(rendered["separator"])

        for line in rendered["header_lines"]:
            printer.text(line)
        printer.text(rendered["separator"])

        for line in rendered["item_lines"]:
            printer.text(line)
        printer.text(rendered["separator"])

        for line in rendered["summary_lines"]:
            printer.text(line)

        printer.text(rendered["double_sep"])
        printer.set(align="left", bold=True, double_height=True, double_width=False)
        printer.text(rendered["total_line"])
        printer.set(align="left", bold=False, double_height=False, double_width=False)
        printer.text(rendered["double_sep"])

        for line in rendered["payment_lines"]:
            printer.text(line)
        printer.text(rendered["separator"])

        for line in rendered["tax_lines"]:
            printer.text(line)
        printer.text(rendered["separator"])

        printer.set(align="center", bold=False, double_height=False, double_width=False)
        printer.text("Vielen Dank für Ihren Einkauf!\n\n")
        printer.cut()


class PrinterHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        printer: EpsonReceiptPrinter,
    ) -> None:
        self.printer = printer
        super().__init__(server_address, PrinterRequestHandler)


class PrinterRequestHandler(BaseHTTPRequestHandler):
    server: PrinterHTTPServer

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("%s - %s", self.address_string(), fmt % args)

    def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
        raw = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.end_headers()
        self.wfile.write(raw)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("Ungültiges JSON im Request-Body") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON-Body muss ein Objekt sein")
        return data

    def do_OPTIONS(self) -> None:  # noqa: N802
        self._send_json(200, {"status": "ok"})

    def do_GET(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/")
        query = urllib.parse.parse_qs(parsed.query)

        if path in ("", "/health"):
            self._send_json(200, self.server.printer.health_info())
        elif path == "/open_drawer":
            mock_param = query.get("mock", [""])[0].lower() in ("1", "true", "yes")
            pin_raw = query.get("pin", ["2"])[0]
            try:
                pin = int(pin_raw)
                result = self.server.printer.open_drawer(pin=pin, mock=mock_param)
                self._send_json(200, result)
            except ValueError as exc:
                self._send_json(400, {"success": False, "status": "error", "result_message": str(exc)})
            except Exception as exc:
                logger.exception("Error opening cash drawer")
                self._send_json(
                    500,
                    {
                        "success": False,
                        "status": "error",
                        "result_message": f"Fehler beim Öffnen der Kassenschublade: {exc}",
                    },
                )
        else:
            self._send_json(404, {"success": False, "error": f"Unbekannter Pfad: {self.path}"})

    def do_POST(self) -> None:  # noqa: N802
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path.rstrip("/")
        try:
            payload = self._read_json_body()
        except ValueError as exc:
            self._send_json(400, {"success": False, "status": "error", "result_message": str(exc)})
            return

        logger.info("Received request for path %s", path)
        if path == "/reconnect":
            try:
                result = self.server.printer.reconnect()
                self._send_json(200, result)
            except Exception as exc:
                logger.exception("Error reconnecting USB printer")
                self._send_json(
                    500,
                    {
                        "success": False,
                        "status": "error",
                        "result_message": f"Fehler beim Neuverbinden des Druckers: {exc}",
                    },
                )
            return

        if path == "/open_drawer":
            try:
                pin = int(payload.get("pin", 2))
                mock_param = bool(payload.get("mock"))
                result = self.server.printer.open_drawer(pin=pin, mock=mock_param)
                self._send_json(200, result)
            except ValueError as exc:
                self._send_json(400, {"success": False, "status": "error", "result_message": str(exc)})
            except Exception as exc:
                logger.exception("Error opening cash drawer")
                self._send_json(
                    500,
                    {
                        "success": False,
                        "status": "error",
                        "result_message": f"Fehler beim Öffnen der Kassenschublade: {exc}",
                    },
                )
            return

        if path not in ("/print", "/print_slip"):
            self._send_json(
                404,
                {"success": False, "status": "error", "result_message": f"Unbekannter Pfad: {path}"},
            )
            return

        try:
            result = self.server.printer.print_receipt(payload)
            self._send_json(200, result)
        except ValueError as exc:
            self._send_json(400, {"success": False, "status": "error", "result_message": str(exc)})
        except Exception as exc:
            logger.exception("Error printing receipt")
            self._send_json(
                500,
                {
                    "success": False,
                    "status": "error",
                    "result_message": f"Druckfehler: {exc}",
                },
            )


def parse_hex_id(value: str) -> int:
    value = value.strip().lower()
    if value.startswith("0x"):
        return int(value, 16)
    return int(value, 16)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Epson TM-m30 (04b8:0e20) HTTP/JSON Receipt Printer Server"
    )
    parser.add_argument(
        "--host",
        default=os.environ.get("PRINTER_HOST", "0.0.0.0"),
        help="HTTP bind address (default: 0.0.0.0)",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=int(os.environ.get("PRINTER_PORT", "8081")),
        help="HTTP bind port (default: 8081)",
    )
    parser.add_argument(
        "--vendor-id",
        type=parse_hex_id,
        default=parse_hex_id(os.environ.get("PRINTER_VENDOR_ID", "04b8")),
        help="USB Vendor ID in hex (default: 04b8)",
    )
    parser.add_argument(
        "--product-id",
        type=parse_hex_id,
        default=parse_hex_id(os.environ.get("PRINTER_PRODUCT_ID", "0e20")),
        help="USB Product ID in hex (default: 0e20)",
    )
    parser.add_argument(
        "--usb-timeout-ms",
        type=int,
        default=int(os.environ.get("PRINTER_USB_TIMEOUT_MS", str(DEFAULT_USB_TIMEOUT_MS))),
        help=f"USB bulk write timeout in milliseconds (default: {DEFAULT_USB_TIMEOUT_MS})",
    )
    parser.add_argument(
        "--mock",
        action="store_true",
        default=os.environ.get("PRINTER_MOCK", "").lower() in ("1", "true", "yes"),
        help="Enable mock mode (prints receipt to console without physical USB printer)",
    )
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    printer = EpsonReceiptPrinter(
        vendor_id=args.vendor_id,
        product_id=args.product_id,
        default_mock=args.mock,
        usb_timeout_ms=args.usb_timeout_ms,
    )

    if not args.mock:
        try:
            printer.connect()
        except Exception as exc:
            logger.warning(
                "Initial USB connect to %04x:%04x deferred (will retry on first request): %s",
                args.vendor_id,
                args.product_id,
                exc,
            )

    server = PrinterHTTPServer((args.host, args.port), printer=printer)

    def _handle_sigterm(_signum: int, _frame: Any) -> None:
        logger.info("Received SIGTERM, shutting down Receipt Printer Server...")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _handle_sigterm)

    logger.info(
        "Receipt Printer Server listening on http://%s:%d (USB=%04x:%04x, timeout_ms=%d, default_mock=%s)",
        args.host,
        args.port,
        args.vendor_id,
        args.product_id,
        args.usb_timeout_ms,
        args.mock,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        logger.info("Shutting down Receipt Printer Server...")
    finally:
        server.server_close()
        printer.close()


if __name__ == "__main__":
    main()

