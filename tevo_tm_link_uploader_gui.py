# tevo_tm_link_uploader_gui.py
import base64
import csv
import hashlib
import hmac
import json
import re
import threading
from dataclasses import dataclass
from typing import Dict, Optional, Tuple, List

import requests
import tkinter as tk
from tkinter import filedialog, messagebox, ttk


# ---------------- TEvo config & signing ----------------

@dataclass
class TevoConfig:
    env: str  # 'prod' or 'sandbox'
    token: str
    secret: str

    @property
    def host(self) -> str:
        return "api.sandbox.ticketevolution.com" if self.env == "sandbox" else "api.ticketevolution.com"

    @property
    def base_url(self) -> str:
        return f"https://{self.host}"

    @property
    def api_version(self) -> str:
        return "v9"


def hmac_sha256_b64(key: str, msg: str) -> str:
    digest = hmac.new(key.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def build_canonical(method: str, host: str, path: str, query: Optional[Dict] = None, body: str = "") -> str:
    m = method.upper()
    if m in ("GET", "DELETE"):
        suffix = "?"
        if query and len(query):
            parts = [f"{requests.utils.quote(str(k), safe='')}={requests.utils.quote(str(query[k]), safe='')}"
                     for k in sorted(query.keys())]
            suffix = "?" + "&".join(parts)
        return f"{m} {host}{path}{suffix}"
    # writes sign raw body after '?'
    return f"{m} {host}{path}?{body}"


# ---------------- TEvo API calls ----------------

def tevo_get_order(cfg: TevoConfig, order_id: str, timeout: int = 30) -> Dict:
    path_only = f"/{cfg.api_version}/orders/{order_id}"
    url = f"{cfg.base_url}{path_only}"

    canonical = build_canonical("GET", cfg.host, path_only)
    signature = hmac_sha256_b64(cfg.secret, canonical)

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Token": cfg.token,
        "X-Signature": signature
    }
    resp = requests.get(url, headers=headers, timeout=timeout)
    if not (200 <= resp.status_code < 300):
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text.strip()} | canonical={canonical}")
    return resp.json()


def tevo_complete_shipment_with_tm_link(cfg: TevoConfig, shipment_id: int, tm_link: str,
                                        transfer_source: Optional[str] = None, timeout: int = 30) -> Dict:
    path_only = f"/{cfg.api_version}/shipments/{shipment_id}/complete"
    url = f"{cfg.base_url}{path_only}"

    payload = {"tm_mobile_link": tm_link}
    if transfer_source:
        payload["transfer_source"] = transfer_source

    body = json.dumps(payload, separators=(",", ":"))  # compact for signature parity
    canonical = build_canonical("PUT", cfg.host, path_only, body=body)
    signature = hmac_sha256_b64(cfg.secret, canonical)

    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Token": cfg.token,
        "X-Signature": signature
    }
    resp = requests.put(url, headers=headers, data=body, timeout=timeout)
    if not (200 <= resp.status_code < 300):
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text.strip()} | canonical={canonical}")
    return resp.json()


# ---------------- CSV helpers ----------------

ORDER_COL_CANDIDATES = {"order_id", "id", "tevo_order_id", "orderid"}
LINK_COL_CANDIDATES = {"tm_mobile_link", "transfer_link", "tm_link", "link"}

def _normalize_header(hs: List[str]) -> List[str]:
    return [ (h or "").strip().lstrip("\ufeff") for h in (hs or []) ]

def _read_csv(path: str) -> Tuple[List[Dict[str, str]], List[str]]:
    """
    Robust CSV reader:
      - handles UTF-8 BOM
      - tries comma, tab, semicolon, pipe
      - falls back to headerless (rightmost non-empty cell per row as 'order_id')
    """
    def _try_with(delim):
        with open(path, "r", encoding="utf-8-sig", newline="") as f:
            dr = csv.DictReader(f, delimiter=delim)
            header = _normalize_header(dr.fieldnames)
            rows = []
            for row in dr:
                rows.append({ (k or "").strip().lstrip("\ufeff"): (v or "").strip() for k, v in row.items() })
        return rows, header

    # try comma first
    rows, header = _try_with(",")
    if header:
        return rows, header

    for d in ("\t", ";", "|"):
        rows, header = _try_with(d)
        if header:
            return rows, header

    # headerless fallback
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        table = [r for r in reader]
    rows_out = []
    for r in table:
        # choose rightmost non-empty cell
        non_empty = [c.strip() for c in r if c and c.strip()]
        val = non_empty[-1] if non_empty else ""
        if val:
            rows_out.append({"order_id": val})
    return rows_out, ["order_id"]

def find_col(header: List[str], candidates: set) -> Optional[str]:
    lower = [h.lower() for h in header]
    for h in header:
        if h.strip().lower() in candidates:
            return h
    # also allow exact lowercase match if header casing differs
    for cand in candidates:
        if cand in lower:
            idx = lower.index(cand)
            return header[idx]
    return None


# ---------------- GUI app ----------------

class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("TEvo — Upload TM Link & Complete Shipment")
        self.geometry("760x520")

        self.env_var = tk.StringVar(value="prod")
        self.token_var = tk.StringVar()
        self.secret_var = tk.StringVar()
        self.transfer_source_var = tk.StringVar(value="AM")  # default like your curl

        self.input_path = tk.StringVar()
        self.output_path = tk.StringVar()

        self._build_ui()
        self._worker_thread: Optional[threading.Thread] = None

    def _build_ui(self):
        pad = {"padx": 8, "pady": 6}
        frm = ttk.Frame(self)
        frm.pack(fill="both", expand=True, **pad)

        # Row: env
        env_row = ttk.Frame(frm); env_row.pack(fill="x", **pad)
        ttk.Label(env_row, text="Environment:").pack(side="left")
        ttk.Radiobutton(env_row, text="Prod", variable=self.env_var, value="prod").pack(side="left", padx=6)
        ttk.Radiobutton(env_row, text="Sandbox", variable=self.env_var, value="sandbox").pack(side="left")

        # Row: token/secret
        t_row = ttk.Frame(frm); t_row.pack(fill="x", **pad)
        ttk.Label(t_row, text="TEVO_AUTH_TOKEN:").pack(side="left")
        ttk.Entry(t_row, textvariable=self.token_var, width=62).pack(side="left", padx=6)

        s_row = ttk.Frame(frm); s_row.pack(fill="x", **pad)
        ttk.Label(s_row, text="TEVO_API_SECRET:").pack(side="left")
        ttk.Entry(s_row, textvariable=self.secret_var, show="•", width=62).pack(side="left", padx=6)

        # Row: transfer_source
        ts_row = ttk.Frame(frm); ts_row.pack(fill="x", **pad)
        ttk.Label(ts_row, text="transfer_source (optional):").pack(side="left")
        ttk.Entry(ts_row, textvariable=self.transfer_source_var, width=12).pack(side="left", padx=6)
        ttk.Label(ts_row, text="Examples: AM, TM, FE, etc. Leave blank to omit").pack(side="left")

        # Row: Input
        i_row = ttk.Frame(frm); i_row.pack(fill="x", **pad)
        ttk.Label(i_row, text="Input CSV (order_id, tm_mobile_link):").pack(side="left")
        ttk.Entry(i_row, textvariable=self.input_path, width=50).pack(side="left", padx=6)
        ttk.Button(i_row, text="Browse…", command=self.browse_input).pack(side="left")

        # Row: Output
        o_row = ttk.Frame(frm); o_row.pack(fill="x", **pad)
        ttk.Label(o_row, text="Output CSV:").pack(side="left")
        ttk.Entry(o_row, textvariable=self.output_path, width=50).pack(side="left", padx=6)
        ttk.Button(o_row, text="Browse…", command=self.browse_output).pack(side="left")

        # Row: Run
        run_row = ttk.Frame(frm); run_row.pack(fill="x", **pad)
        ttk.Button(run_row, text="Run Upload & Complete", command=self.run_upload).pack(side="left")

        # Log
        ttk.Label(frm, text="Log:").pack(anchor="w", padx=2)
        self.log = tk.Text(frm, height=14)
        self.log.pack(fill="both", expand=True, **pad)

        # Help
        help_txt = (
            "CSV headers accepted:\n"
            "  - Order column: order_id, id, tevo_order_id, orderid\n"
            "  - Link column: tm_mobile_link, transfer_link, tm_link, link\n"
            "If multiple links needed, separate with commas — API accepts a comma-separated string."
        )
        ttk.Label(frm, text=help_txt, foreground="#555").pack(anchor="w", padx=10, pady=(0,10))

    # UI handlers
    def browse_input(self):
        path = filedialog.askopenfilename(
            title="Select input CSV",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")]
        )
        if path:
            self.input_path.set(path)

    def browse_output(self):
        path = filedialog.asksaveasfilename(
            title="Select output CSV",
            defaultextension=".csv",
            filetypes=[("CSV files", "*.csv"), ("All files", "*.*")]
        )
        if path:
            self.output_path.set(path)

    def logln(self, msg: str):
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.update_idletasks()

    def run_upload(self):
        if self._worker_thread and self._worker_thread.is_alive():
            messagebox.showinfo("Busy", "Processing is already running.")
            return

        token = self.token_var.get().strip()
        secret = self.secret_var.get().strip()
        env = self.env_var.get().strip()
        inp = self.input_path.get().strip()
        outp = self.output_path.get().strip()

        if not token or not secret:
            messagebox.showerror("Missing credentials", "Enter TEVO_AUTH_TOKEN and TEVO_API_SECRET.")
            return
        if not inp:
            messagebox.showerror("Missing input", "Choose an input CSV.")
            return
        if not outp:
            messagebox.showerror("Missing output", "Choose an output CSV path.")
            return

        cfg = TevoConfig(env=env, token=token, secret=secret)
        transfer_source = self.transfer_source_var.get().strip() or None

        self._worker_thread = threading.Thread(
            target=self._process, args=(cfg, inp, outp, transfer_source), daemon=True
        )
        self._worker_thread.start()

    # Core process
    def _process(self, cfg: TevoConfig, input_csv: str, output_csv: str, transfer_source: Optional[str]):
        try:
            rows, header = _read_csv(input_csv)

            order_col = find_col(header, ORDER_COL_CANDIDATES)
            link_col  = find_col(header, LINK_COL_CANDIDATES)

            if not order_col:
                self.logln(f"Could not find order column. Headers: {header}")
                messagebox.showerror("Missing column", "Add an 'order_id' (or 'id') column.")
                return
            if not link_col:
                self.logln(f"Could not find link column. Headers: {header}")
                messagebox.showerror("Missing column", "Add 'tm_mobile_link' (or 'transfer_link') column.")
                return

            self.logln(f"Using columns → order: '{order_col}', link: '{link_col}'.")
            out_rows = [["order_id", "shipment_id", "state", "tm_mobile_link", "transfer_source", "error"]]

            for idx, r in enumerate(rows, start=1):
                order_id = (r.get(order_col) or "").strip()
                tm_link  = (r.get(link_col) or "").strip()

                if not order_id:
                    out_rows.append(["", "", "", "", transfer_source or "", "Missing order_id"])
                    continue
                if not tm_link:
                    out_rows.append([order_id, "", "", "", transfer_source or "", "Missing tm_mobile_link"])
                    self.logln(f"[{idx}] {order_id} ERROR: missing tm_mobile_link")
                    continue

                # TE allows multiple URLs as comma-separated string; normalize whitespace
                tm_link_clean = ",".join([s.strip() for s in tm_link.split(",") if s.strip()])

                try:
                    # 1) fetch order → first shipment id
                    order = tevo_get_order(cfg, order_id)
                    shipments = order.get("shipments") or []
                    first = shipments[0] if shipments else None
                    if not (first and first.get("id")):
                        raise RuntimeError("No shipment id found on order.")

                    shipment_id = int(first["id"])

                    # 2) PUT complete with link (+ optional transfer_source)
                    res = tevo_complete_shipment_with_tm_link(
                        cfg, shipment_id, tm_link_clean, transfer_source=transfer_source
                    )
                    state = res.get("state") or "unknown"

                    out_rows.append([order_id, str(shipment_id), state, tm_link_clean, transfer_source or "", ""])
                    self.logln(f"[{idx}] {order_id} ✓ shipment {shipment_id} → {state}")
                except Exception as e:
                    msg = str(e)
                    out_rows.append([order_id, "", "", tm_link_clean, transfer_source or "", msg])
                    self.logln(f"[{idx}] {order_id} ERROR: {msg}")

            self._write_csv(output_csv, out_rows)
            self.logln(f"Done. Wrote {len(out_rows)-1} rows → {output_csv}")
            messagebox.showinfo("Complete", f"Exported results to:\n{output_csv}")

        except Exception as e:
            self.logln(f"Fatal error: {e}")
            messagebox.showerror("Error", str(e))

    @staticmethod
    def _write_csv(path: str, rows: List[List[str]]):
        with open(path, "w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerows(rows)


if __name__ == "__main__":
    App().mainloop()
