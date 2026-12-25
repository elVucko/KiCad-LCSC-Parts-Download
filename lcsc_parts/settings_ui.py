from __future__ import annotations

import math
import threading

import wx
import wx.adv

from .supplier_parts import DigiKeyClient, SupplierError, farnell_number, mouser_number

SUPPLIER_FIELDS = ("mouser_enabled", "mouser_api_key", "digikey_enabled", "digikey_client_id",
                   "digikey_client_secret", "farnell_enabled", "farnell_api_key")
TEST_PART = ("NE555P", "Texas Instruments")

def settings_bitmap(size: int, colour: str):
    points = []
    for tooth in range(8):
        for offset, radius in ((0, 8), (0.18, 8), (0.28, 11), (0.72, 11), (0.82, 8)):
            angle = (tooth + offset) * math.tau / 8
            points.append(f"{12 + radius * math.cos(angle):.2f},{12 + radius * math.sin(angle):.2f}")
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" width="24" height="24" viewBox="0 0 24 24">'
           f'<path fill="{colour}" fill-rule="evenodd" d="M {" L ".join(points)} Z '
           'M 12,8.5 a 3.5,3.5 0 1,0 0,7 a 3.5,3.5 0 1,0 0,-7 Z"/></svg>')
    return wx.BitmapBundle.FromSVG(svg.encode("utf-8"), wx.Size(size, size)).GetBitmap(wx.Size(size, size))


class SupplierSettingsDialog(wx.Dialog):
    def __init__(self, parent, settings):
        super().__init__(parent, title="Settings - distributor part numbers")
        self._secrets = []
        self._controls = {}
        root = wx.BoxSizer(wx.VERTICAL)
        root.Add(wx.StaticText(self, label="Ticked distributors are written to downloaded symbols."),
                 0, wx.ALL, self.FromDIP(10))
        self._add_provider(root, settings, "Mouser", "mouser_enabled",
                           [("API key", "mouser_api_key", True)],
                           "https://www.mouser.com/api-search/")
        self._add_provider(root, settings, "DigiKey", "digikey_enabled",
                           [("Client ID", "digikey_client_id", False),
                            ("Client secret", "digikey_client_secret", True)],
                           "https://developer.digikey.com/")
        self._add_provider(root, settings, "Farnell", "farnell_enabled",
                           [("API key", "farnell_api_key", True)],
                           "https://partner.element14.com/")

        show = wx.CheckBox(self, label="Show keys")
        show.Bind(wx.EVT_CHECKBOX, lambda e: self._show_keys(e.IsChecked()))
        root.Add(show, 0, wx.LEFT | wx.TOP, self.FromDIP(10))
        note = wx.StaticText(self, label="Keys are stored unencrypted on this computer.")
        note.SetForegroundColour(wx.SystemSettings.GetColour(wx.SYS_COLOUR_GRAYTEXT))
        root.Add(note, 0, wx.LEFT | wx.TOP, self.FromDIP(10))
        buttons = wx.BoxSizer(wx.HORIZONTAL)
        buttons.AddStretchSpacer()
        ok = wx.Button(self, wx.ID_OK)
        ok.SetDefault()
        buttons.Add(ok, 0, wx.RIGHT, self.FromDIP(8))
        buttons.Add(wx.Button(self, wx.ID_CANCEL), 0)
        root.Add(buttons, 0, wx.EXPAND | wx.ALL, self.FromDIP(10))
        self.SetSizerAndFit(root)
        self.CentreOnParent()
        self.Bind(wx.EVT_BUTTON, self._on_ok, id=wx.ID_OK)

    def _add_provider(self, root, settings, title, enabled, fields, url):
        box = wx.StaticBoxSizer(wx.VERTICAL, self, title)
        parent = box.GetStaticBox()
        gap = self.FromDIP(8)
        check = wx.CheckBox(parent, label=f"Write {title} Part Number")
        check.SetValue(getattr(settings, enabled))
        self._controls[enabled] = check
        box.Add(check, 0, wx.ALL, gap)
        grid = wx.FlexGridSizer(cols=2, vgap=gap, hgap=gap)
        grid.AddGrowableCol(1, 1)
        for label, name, secret in fields:
            grid.Add(wx.StaticText(parent, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
            value = getattr(settings, name)
            size = self.FromDIP(wx.Size(320, -1))
            if secret:
                row = wx.BoxSizer(wx.VERTICAL)
                control = wx.TextCtrl(parent, value=value, size=size, style=wx.TE_PASSWORD)
                plain = wx.TextCtrl(parent, value=value, size=size)
                plain.Hide()
                row.Add(control, 0, wx.EXPAND)
                row.Add(plain, 0, wx.EXPAND)
                self._secrets.append((name, control, plain))
                grid.Add(row, 1, wx.EXPAND)
            else:
                control = wx.TextCtrl(parent, value=value, size=size)
                grid.Add(control, 1, wx.EXPAND)
            self._controls[name] = control
        box.Add(grid, 0, wx.EXPAND | wx.LEFT | wx.RIGHT, gap)
        row = wx.BoxSizer(wx.HORIZONTAL)
        test = wx.Button(parent, label="Test connection")
        result = wx.StaticText(parent, label="")
        test.Bind(wx.EVT_BUTTON, lambda _e: self._test(title, test, result))
        row.Add(test, 0, wx.RIGHT, gap)
        row.Add(result, 1, wx.ALIGN_CENTER_VERTICAL)
        row.Add(wx.adv.HyperlinkCtrl(parent, label="Get API key", url=url), 0,
                wx.ALIGN_CENTER_VERTICAL)
        box.Add(row, 0, wx.EXPAND | wx.ALL, gap)
        root.Add(box, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, gap)

    def _show_keys(self, show):
        for name, hidden, plain in self._secrets:
            source = self._controls[name]
            target = plain if show else hidden
            target.ChangeValue(source.GetValue())
            hidden.Show(not show)
            plain.Show(show)
            self._controls[name] = target
        self.Layout()

    def _test(self, title, button, label):
        values = self.values()
        mpn, maker = TEST_PART
        if title == "Mouser":
            call = lambda: mouser_number(mpn, maker, values["mouser_api_key"])
        elif title == "DigiKey":
            client = DigiKeyClient(values["digikey_client_id"], values["digikey_client_secret"])
            call = lambda: client.number(mpn, maker)
        else:
            call = lambda: farnell_number(mpn, maker, values["farnell_api_key"])
        button.Disable()
        label.SetLabel("Testing...")

        def done(text):
            if self:
                button.Enable()
                failed = text.startswith("Failed")
                label.SetLabel("Failed" if failed else text)
                if failed:
                    hint = ("\n\nUse a Production app (not Sandbox) with Product Information V4 enabled."
                            if title == "DigiKey" and ("sign-in" in text or "HTTP 401" in text
                                                     or "HTTP 403" in text) else "")
                    wx.MessageBox(text + hint, f"{title} test", wx.OK | wx.ICON_WARNING, self)

        def work():
            try:
                number = call()
                text = f"OK: {number}" if number else "Connected, test part not found"
            except SupplierError as exc:
                text = f"Failed: {exc}"
            except Exception:
                text = "Failed: unexpected response"
            wx.CallAfter(done, text)

        threading.Thread(target=work, daemon=True).start()

    def _on_ok(self, _event):
        values = self.values()
        if bool(values["digikey_client_id"]) != bool(values["digikey_client_secret"]):
            wx.MessageBox("Enter both the DigiKey Client ID and Client Secret.",
                          "Settings", wx.OK | wx.ICON_WARNING, self)
            return
        self.EndModal(wx.ID_OK)

    def values(self) -> dict:
        result = {}
        for name, control in self._controls.items():
            value = control.GetValue()
            result[name] = value if isinstance(value, bool) else value.strip()
        return result
