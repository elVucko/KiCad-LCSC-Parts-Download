from __future__ import annotations

import wx

from .ui_colours import palette

COLUMNS = (("LCSC", 75), ("Symbol", 120), ("Footprint", 80), ("3D model", 70), ("Qty", 70),
           ("LCSC / pc", 108), ("JLCPCB / pc", 108), ("Mouser / pc", 108), ("DigiKey / pc", 108),
           ("Farnell / pc", 108), ("Last check", 85))
QTY_COLUMN = 4
STRETCH_COLUMN = 1


class ComponentTable(wx.ScrolledWindow):
    def __init__(self, parent, on_check, on_quantity, on_open):
        super().__init__(parent, style=wx.HSCROLL | wx.VSCROLL | wx.BORDER_SIMPLE)
        self.SetScrollRate(12, 12)
        self.on_check, self.on_quantity, self.on_open = on_check, on_quantity, on_open
        self.controls = []
        self.updating = False
        self.colours = palette()
        self.SetBackgroundColour(self.colours["base"])
        self.list = wx.BoxSizer(wx.VERTICAL)
        self.SetSizer(self.list)

    def _row_panel(self, colour):
        panel = wx.Panel(self)
        panel.SetBackgroundColour(self.colours[colour])
        sizer = wx.BoxSizer(wx.HORIZONTAL)
        panel.SetSizer(sizer)
        self.list.Add(panel, 0, wx.EXPAND)
        return panel, sizer

    def _add_cell(self, sizer, control, column):
        control.SetMinSize(wx.Size(self.FromDIP(COLUMNS[column][1]), -1))
        sizer.Add(control, int(column == STRETCH_COLUMN), wx.ALIGN_CENTER_VERTICAL | wx.ALL, 4)

    def _add_header(self):
        panel, sizer = self._row_panel("header")
        sizer.AddSpacer(self.FromDIP(32))
        for column, (title, _) in enumerate(COLUMNS):
            label = wx.StaticText(panel, label=title)
            label.SetFont(label.GetFont().Bold())
            self._add_cell(sizer, label, column)

    def _add_row(self, index, row, checked, values):
        panel, sizer = self._row_panel("base")
        check = wx.CheckBox(panel, size=wx.Size(self.FromDIP(24), -1))
        check.SetValue(checked)
        check.Bind(wx.EVT_CHECKBOX, lambda event: self.check_event(event, index))
        sizer.Add(check, 0, wx.ALIGN_CENTER_VERTICAL | wx.LEFT, 8)
        cells = []
        for column, value in enumerate(values):
            if column == QTY_COLUMN:
                cell = wx.SpinCtrl(panel, value=str(row["quantity"]), initial=row["quantity"],
                                   min=1, max=1000000, style=wx.SP_ARROW_KEYS)
                cell.Bind(wx.EVT_TEXT, lambda event: self.quantity_text(event, index))
                cell.Bind(wx.EVT_SPINCTRL, lambda event: self.quantity_spin(event, index))
            else:
                cell = wx.StaticText(panel, label=value,
                                     style=wx.ST_ELLIPSIZE_END | wx.ST_NO_AUTORESIZE)
                cell.SetToolTip(value)
                cell.Bind(wx.EVT_LEFT_DCLICK, lambda event: self.on_open(index))
            cells.append(cell)
            self._add_cell(sizer, cell, column)
        panel.Bind(wx.EVT_LEFT_DCLICK, lambda event: self.on_open(index))
        self.controls.append((panel, check, cells))
        self.shade_row(index, checked)

    def rebuild(self, rows, checked, values_for):
        position = self.GetViewStart()
        self.updating = True
        self.Freeze()
        try:
            self.list.Clear(delete_windows=True)
            self.controls = []
            self._add_header()
            for index, row in enumerate(rows):
                self._add_row(index, row, row["name"] in checked, values_for(row))
            self.Layout()
            self.FitInside()
            self.Scroll(*position)
        finally:
            self.Thaw()
            self.updating = False

    def check_event(self, event, index):
        if not self.updating:
            checked = event.IsChecked()
            self.shade_row(index, checked)
            self.on_check(index, checked)

    def shade_row(self, index, checked):
        if not 0 <= index < len(self.controls):
            return
        panel, check, cells = self.controls[index]
        colour = self.colours["selected" if checked else "stripe" if index % 2 else "base"]
        for window in (panel, check, *[c for i, c in enumerate(cells) if i != QTY_COLUMN]):
            window.SetBackgroundColour(colour)
        panel.Refresh()

    def quantity_text(self, event, index):
        if not self.updating:
            self.on_quantity(index, event.GetString())
        event.Skip()

    def quantity_spin(self, event, index):
        if not self.updating:
            self.on_quantity(index, str(event.GetPosition()))
        event.Skip()

    def set_checked(self, checked, rows):
        self.updating = True
        try:
            for index, ((_, control, _), row) in enumerate(zip(self.controls, rows)):
                value = row["name"] in checked
                control.SetValue(value)
                self.shade_row(index, value)
        finally:
            self.updating = False

    def update_values(self, index, values):
        if not 0 <= index < len(self.controls):
            return
        for column, (cell, value) in enumerate(zip(self.controls[index][2], values)):
            if column != QTY_COLUMN:
                cell.SetLabel(value)
                cell.SetToolTip(value)
