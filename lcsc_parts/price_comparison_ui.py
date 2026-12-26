from __future__ import annotations

import wx

from .library_prices import PRICE_SUPPLIERS, last_check, money, purchase_quote


class PriceComparisonDialog(wx.Dialog):
    def __init__(self, parent, row):
        super().__init__(parent, title="Price comparison", size=wx.Size(860, 530),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.row = row
        root = wx.BoxSizer(wx.VERTICAL)
        title = wx.StaticText(self, label=f'{row["id"]}  ·  {row["name"]}')
        font = title.GetFont()
        font.SetPointSize(font.GetPointSize() + 3)
        font.SetWeight(wx.FONTWEIGHT_BOLD)
        title.SetFont(font)
        root.Add(title, 0, wx.LEFT | wx.RIGHT | wx.TOP, 16)
        root.Add(wx.StaticText(self, label="Prices are shown per individual piece."),
                 0, wx.LEFT | wx.RIGHT | wx.TOP, 16)
        quantity_row = wx.BoxSizer(wx.HORIZONTAL)
        quantity_row.Add(wx.StaticText(self, label="Required quantity"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 10)
        self.quantity = wx.SpinCtrl(self, min=1, max=1000000, initial=row.get("quantity", 1), size=wx.Size(100, -1))
        self.quantity.Bind(wx.EVT_SPINCTRL, self.on_quantity)
        self.quantity.Bind(wx.EVT_TEXT, self.on_quantity)
        quantity_row.Add(self.quantity, 0, wx.ALIGN_CENTER_VERTICAL)
        root.Add(quantity_row, 0, wx.ALL, 16)

        self.table = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_SINGLE_SEL | wx.LC_HRULES)
        for i, (label, width) in enumerate((("Distributor", 100), ("Part number", 130),
                                            ("Price / piece", 135), ("Total", 125),
                                            ("Last checked (local)", 165), ("Status", 185))):
            self.table.InsertColumn(i, label, width=width)
        self.table.Bind(wx.EVT_LIST_ITEM_SELECTED, self.on_supplier)
        root.Add(self.table, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 16)
        self.tier_title = wx.StaticText(self, label="Quantity breaks")
        self.tier_title.SetFont(self.tier_title.GetFont().Bold())
        root.Add(self.tier_title, 0, wx.LEFT | wx.RIGHT | wx.TOP, 16)
        self.tiers = wx.ListCtrl(self, style=wx.LC_REPORT | wx.LC_HRULES)
        self.tiers.InsertColumn(0, "Minimum quantity", width=170)
        self.tiers.InsertColumn(1, "Price / piece", width=180)
        root.Add(self.tiers, 1, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 16)
        self.note = wx.StaticText(self, label="Select a distributor to view quantity breaks.")
        root.Add(self.note, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.TOP, 16)
        bottom = wx.BoxSizer(wx.HORIZONTAL)
        bottom.Add(wx.StaticText(self, label="Shipping, taxes and assembly fees may differ at checkout."),
                   0, wx.ALIGN_CENTER_VERTICAL)
        bottom.AddStretchSpacer()
        close = wx.Button(self, wx.ID_CLOSE, "Close")
        close.Bind(wx.EVT_BUTTON, lambda event: self.EndModal(wx.ID_CLOSE))
        bottom.Add(close)
        root.Add(bottom, 0, wx.EXPAND | wx.ALL, 16)
        self.SetSizer(root)
        self.populate()
        self.table.Select(0)

    def on_quantity(self, event):
        if hasattr(self, "table"):
            self.populate()
        event.Skip()

    def populate(self):
        qty = self.quantity.GetValue()
        selected = self.table.GetFirstSelected()
        self.table.DeleteAllItems()
        candidates = []
        for supplier in PRICE_SUPPLIERS:
            price = self.row.get("prices", {}).get(supplier, {})
            unit, order = purchase_quote(price, qty)
            currency = price.get("currency", "?")
            if unit is not None and not price.get("stale"):
                candidates.append((supplier, currency, unit, order))
        totals = {supplier: unit * order for supplier, _, unit, order in candidates}
        lowest = {}
        for supplier, currency, _, _ in candidates:
            lowest[currency] = min(totals[supplier], lowest.get(currency, totals[supplier]))
        for supplier in PRICE_SUPPLIERS:
            price = self.row.get("prices", {}).get(supplier, {})
            currency = price.get("currency", "?")
            unit, order = purchase_quote(price, qty)
            number = (self.row["id"] if supplier in ("LCSC", "JLCPCB") else
                      self.row.get("properties", {}).get(supplier.lower() + " part number", "") or
                      self.row.get("numbers", {}).get(supplier, ""))
            error = self.row.get("price_errors", {}).get(supplier)
            status = ("Stale" if price.get("stale") else "Lowest total" if supplier in totals
                      and totals[supplier] == lowest[currency]
                      and sum(c == currency for _, c, _, _ in candidates) > 1 else "Available" if unit is not None else "No price")
            if order is not None and order != qty and not price.get("stale"):
                status += f", buy {order}"
            if error and unit is None:
                status = "Unavailable"
            i = self.table.InsertItem(self.table.GetItemCount(), supplier)
            for col, value in enumerate((number or "—", money(unit, currency),
                                         money(unit * order if unit is not None else None, currency),
                                         last_check(self.row, supplier), status), 1):
                self.table.SetItem(i, col, value)
        if selected >= 0:
            self.table.Select(selected)

    def on_supplier(self, event):
        supplier = PRICE_SUPPLIERS[event.GetIndex()]
        price = self.row.get("prices", {}).get(supplier, {})
        currency = price.get("currency", "?")
        self.tier_title.SetLabel(f"{supplier}  ·  Quantity breaks")
        self.tiers.DeleteAllItems()
        for tier in price.get("tiers", []):
            i = self.tiers.InsertItem(self.tiers.GetItemCount(), str(tier["quantity"]))
            self.tiers.SetItem(i, 1, money(tier["price"], currency))
        error = self.row.get("price_errors", {}).get(supplier, "")
        self.note.SetLabel(error or ("Last successful price: " + price["updated"] if price.get("updated") else "No saved price."))
        self.Layout()
