import wx

from .library_prices import PRICE_SUPPLIERS, basket_totals, money
from .ui_colours import palette


class PriceSummary(wx.Panel):
    def __init__(self, parent):
        super().__init__(parent, style=wx.BORDER_SIMPLE)
        self.SetBackgroundColour(palette()["panel"])
        root = wx.BoxSizer(wx.VERTICAL)
        header = wx.BoxSizer(wx.HORIZONTAL)
        self.count = wx.StaticText(self, label="Checked  ·  0 lines  ·  0 pieces")
        self.count.SetFont(self.count.GetFont().Bold())
        header.Add(self.count, 1, wx.ALIGN_CENTER_VERTICAL)
        header.Add(wx.StaticText(self, label="Final total from"), 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 8)
        self.supplier = wx.Choice(self, choices=list(PRICE_SUPPLIERS))
        self.supplier.SetSelection(0)
        self.supplier.Bind(wx.EVT_CHOICE, lambda event: self.render(self.rows))
        header.Add(self.supplier, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 12)
        self.final = wx.StaticText(self, label="—")
        self.final.SetFont(self.final.GetFont().Bold())
        header.Add(self.final, 0, wx.ALIGN_CENTER_VERTICAL)
        root.Add(header, 0, wx.EXPAND | wx.ALL, 10)
        root.Add(wx.StaticLine(self), 0, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        totals = wx.BoxSizer(wx.HORIZONTAL)
        self.amounts = {}
        for supplier in PRICE_SUPPLIERS:
            column = wx.BoxSizer(wx.VERTICAL)
            title = wx.StaticText(self, label=supplier)
            title.SetFont(title.GetFont().Bold())
            column.Add(title, 0, wx.BOTTOM, 3)
            amount = wx.StaticText(self, label="—")
            self.amounts[supplier] = amount
            column.Add(amount)
            totals.Add(column, 1, wx.EXPAND | wx.RIGHT, 8)
        root.Add(totals, 0, wx.EXPAND | wx.ALL, 10)
        self.SetSizer(root)
        self.rows = []
        self.render([])

    def render(self, rows):
        self.rows = rows
        self.count.SetLabel(f"Checked  ·  {len(rows)} lines  ·  {sum(r['quantity'] for r in rows)} pieces")
        totals = basket_totals(rows)
        for supplier, result in totals.items():
            amount = " + ".join(money(float(value), currency) for currency, value in result["totals"].items()) or "—"
            missing = result["unavailable"]
            text = amount + (f"  ·  {missing} missing" if missing else "")
            if result["adjusted"]:
                text += f"  ·  {result['adjusted']} qty raised"
            self.amounts[supplier].SetLabel(text)
            if supplier == self.supplier.GetStringSelection():
                self.final.SetLabel(text)
        self.Layout()
