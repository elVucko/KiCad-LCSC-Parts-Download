from __future__ import annotations

import threading
import traceback

import wx

from .library_manager import (comparison, delete_symbols, project_references, read_state, record_current,
                              save_state, scan_library)
from .bootstrap import log_crash
from .library_prices import PRICE_SUPPLIERS, last_check, money, purchase_quote, update_prices
from .library_reference import update_references
from .price_comparison_ui import PriceComparisonDialog
from .component_table_ui import ComponentTable
from .price_summary_ui import PriceSummary
from . import LIBRARY_BASENAME

class LibraryManagerDialog(wx.Dialog):
    def __init__(self, parent, folder, project, settings):
        super().__init__(parent, title="Library Manager", size=wx.Size(1180, 700),
                         style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
        self.folder, self.project, self.settings = folder, project, settings
        self.rows = []
        self.checked = set()
        self.pending_quantities = {}
        self.quantity_save = None
        self.buttons = []
        self.worker = None
        self.close_requested = False
        self.signature = None
        self.cancel = threading.Event()
        root = wx.BoxSizer(wx.VERTICAL)
        self.table = ComponentTable(self, self.on_check, self.on_quantity, self.open_details)
        root.Add(self.table, 1, wx.EXPAND | wx.LEFT | wx.RIGHT, 10)
        self.summary = PriceSummary(self)
        root.Add(self.summary, 0, wx.EXPAND | wx.ALL, 10)
        self.info = wx.StaticText(self, label="")
        root.Add(self.info, 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.info.Hide()
        root.Add(self._build_actions(), 0, wx.EXPAND | wx.LEFT | wx.RIGHT | wx.BOTTOM, 10)
        self.SetSizer(root)
        self.Bind(wx.EVT_CLOSE, self.on_close)
        self.refresh()
        self.timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.poll_files, self.timer)
        self.timer.Start(4000)

    def _group(self, row, title, commands):
        box = wx.StaticBoxSizer(wx.HORIZONTAL, self, title)
        created = []
        for label, handler, tip in commands:
            button = wx.Button(box.GetStaticBox(), label=label)
            button.SetToolTip(tip)
            button.Bind(wx.EVT_BUTTON, handler)
            box.Add(button, 0, wx.ALL, 4)
            self.buttons.append(button)
            created.append(button)
        row.Add(box, 0, wx.RIGHT, 8)
        return box, created

    def _build_actions(self):
        row = wx.BoxSizer(wx.HORIZONTAL)
        self._group(row, "Selection", (("Check all", self.check_all, "Select every component"),
                                       ("Uncheck all", self.uncheck_all, "Clear the selection")))
        prices, (update, details) = self._group(row, "Prices", (
            ("Update", self.update_selected, "Update prices of checked components"),
            ("Details", self.details, "Check one component, or double-click a row")))
        self.stop = wx.Button(prices.GetStaticBox(), label="Cancel")
        self.stop.Bind(wx.EVT_BUTTON, lambda event: self.cancel.set())
        prices.Add(self.stop, 0, wx.ALL, 4)
        self.stop.Hide()
        _, (_, _, _, _, delete) = self._group(row, "Library", (
            ("Refresh", self.refresh, str(self.folder)),
            ("Compare", self.compare, "Compare a symbol or footprint with the original"),
            ("Get originals", self.originals, "Download the LCSC originals for comparison"),
            ("Set baseline", self.baseline, "Compare later changes with the current files"),
            ("Delete", self.delete, "Delete checked components")))
        self.action_buttons = [details, update, delete]
        row.AddStretchSpacer()
        close = wx.Button(self, wx.ID_CLOSE, "Close")
        close.Bind(wx.EVT_BUTTON, lambda event: self.Close())
        row.Add(close, 0, wx.ALIGN_BOTTOM | wx.BOTTOM, 5)
        return row

    def selected(self):
        return [row for row in self.rows if row["name"] in self.checked]

    def on_check(self, index, checked):
        if 0 <= index < len(self.rows):
            name = self.rows[index]["name"]
            if checked:
                self.checked.add(name)
            else:
                self.checked.discard(name)
            self.update_totals()

    def check_all(self, event):
        self.checked = {r["name"] for r in self.rows}
        self.table.set_checked(self.checked, self.rows)
        self.update_totals()

    def uncheck_all(self, event):
        self.checked.clear()
        self.table.set_checked(self.checked, self.rows)
        self.update_totals()

    def on_quantity(self, index, text):
        if not 0 <= index < len(self.rows):
            return
        try:
            quantity = int(text)
        except (TypeError, ValueError):
            return
        row = self.rows[index]
        if not 1 <= quantity <= 1000000 or row["quantity"] == quantity:
            return
        row["quantity"] = quantity
        self.pending_quantities[row["name"]] = quantity
        self.table.update_values(index, self.row_values(row))
        self.update_totals()
        if self.quantity_save is not None:
            self.quantity_save.Stop()
        self.quantity_save = wx.CallLater(500, self.save_quantities)

    def save_quantities(self):
        self.quantity_save = None
        if not self.pending_quantities:
            return True
        try:
            state = read_state(self.folder)
            state.setdefault("quantities", {}).update(self.pending_quantities)
            save_state(self.folder, state)
            self.pending_quantities.clear()
            self.signature = self.file_signature()
            return True
        except (OSError, ValueError) as exc:
            wx.MessageBox(str(exc), "Set quantity", wx.OK | wx.ICON_WARNING, self)
            return False

    def flush_quantities(self):
        if self.quantity_save is not None:
            self.quantity_save.Stop()
            self.quantity_save = None
        return self.save_quantities()

    def update_totals(self):
        rows = self.selected()
        self.summary.render(rows)
        if self.worker is None:
            self.action_buttons[0].Enable(len(rows) == 1)
            self.action_buttons[1].Enable(bool(rows))
            self.action_buttons[2].Enable(bool(rows))

    def row_values(self, row):
        def price(supplier):
            p = row["prices"].get(supplier, {})
            unit, order = purchase_quote(p, row["quantity"])
            text = money(unit, p.get("currency", "?"))
            for code, sign in (("USD", "$"), ("GBP", "£"), ("EUR", "€")):
                if text.endswith(" " + code):
                    text = sign + text[:-len(code) - 1]
            return (text + (f" →{order}" if order != row["quantity"] else "") +
                    (" *" if p.get("stale") else "")) if unit is not None else "—"
        return (row["id"], row["name"], row["footprint_link"], row["model_link"], str(row["quantity"]),
                *[price(s) for s in PRICE_SUPPLIERS],
                max((last_check(row, s) for s in PRICE_SUPPLIERS if last_check(row, s) != "—"),
                    default="—")[5:16] or "—")

    def refresh(self, event=None):
        if not self.flush_quantities():
            return
        try:
            self.rows = scan_library(self.folder)
        except (OSError, ValueError, IndexError) as exc:
            wx.MessageBox(str(exc), "Library Manager", wx.OK | wx.ICON_WARNING, self)
            return
        self.checked.intersection_update(r["name"] for r in self.rows)
        self.table.rebuild(self.rows, self.checked, self.row_values)
        self.update_totals()
        self.signature = self.file_signature()

    def file_signature(self):
        paths = [self.folder / f"{LIBRARY_BASENAME}.kicad_sym", self.folder / "lcsc_manager.json"]
        fp_dir = self.folder / f"{LIBRARY_BASENAME}.pretty"
        try:
            if fp_dir.is_dir():
                paths.extend(sorted(fp_dir.glob("*.kicad_mod")))
            return tuple((str(p), p.stat().st_mtime_ns, p.stat().st_size) for p in paths if p.is_file())
        except OSError:
            return None

    def poll_files(self, event):
        if self.worker is None and not self.pending_quantities and self.file_signature() != self.signature:
            self.refresh()

    def originals(self, event):
        rows = self.selected()
        if not rows:
            wx.MessageBox("Check the components to download references for.", "LCSC originals", wx.OK, self)
            return
        if wx.MessageBox(f"Download LCSC references for {len(rows)} symbol(s)?\n"
                         "Saved comparison baselines for these symbols will be replaced. CAD files stay unchanged.",
                         "LCSC originals", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_INFORMATION, self) != wx.YES:
            return
        self.start_worker("references", rows)

    def one(self):
        rows = self.selected()
        if len(rows) != 1:
            wx.MessageBox("Check exactly one component.", "Library Manager", wx.OK, self)
            return None
        return rows[0]

    def compare(self, event):
        row = self.one()
        if not row:
            return
        choice = wx.SingleChoiceDialog(self, "Compare with the saved download snapshot.",
                                       "Compare", ["Symbol", "Footprint"])
        try:
            if choice.ShowModal() == wx.ID_OK:
                diff = comparison(self.folder, row["name"], choice.GetStringSelection().lower())
                dlg = wx.Dialog(self, title="Comparison", size=wx.Size(800, 500),
                                style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
                box = wx.BoxSizer(wx.VERTICAL)
                box.Add(wx.TextCtrl(dlg, value=diff, style=wx.TE_MULTILINE | wx.TE_READONLY | wx.TE_DONTWRAP),
                        1, wx.EXPAND | wx.ALL, 8)
                dlg.SetSizer(box)
                dlg.ShowModal()
                dlg.Destroy()
        finally:
            choice.Destroy()

    def baseline(self, event):
        if not self.flush_quantities():
            return
        rows = self.selected()
        if not rows:
            return
        if wx.MessageBox("Use the current local versions as the new comparison baseline?\n"
                         "This replaces any saved baseline for the selected symbols.", "Set baseline",
                         wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING, self) != wx.YES:
            return
        try:
            record_current(self.folder, {r["name"] for r in rows})
            self.refresh()
        except (OSError, ValueError, IndexError) as exc:
            wx.MessageBox(str(exc), "Set baseline", wx.OK | wx.ICON_WARNING, self)

    def details(self, event):
        row = self.one()
        if row:
            self.show_details(row)

    def open_details(self, index):
        if self.worker is None and 0 <= index < len(self.rows):
            self.show_details(self.rows[index])

    def show_details(self, row):
        dlg = PriceComparisonDialog(self, row)
        try:
            dlg.ShowModal()
        finally:
            dlg.Destroy()

    def update_selected(self, event):
        rows = self.selected()
        if not rows:
            wx.MessageBox("Check the components to update.", "Update prices", wx.OK, self)
            return
        self.start_worker("prices", rows)

    def start_worker(self, kind, rows):
        if not rows:
            return
        if not self.flush_quantities():
            return
        try:
            state = read_state(self.folder)
        except (OSError, ValueError) as exc:
            wx.MessageBox(str(exc), "Prices", wx.OK | wx.ICON_WARNING, self)
            return
        self.cancel.clear()
        self.progress_count = 0
        self.progress_total = len(rows)
        self.info.SetLabel(f"Checking {len(rows)} LCSC references..." if kind == "references"
                           else f"Updating prices for {len(rows)} symbol(s)...")
        self.info.Show()
        for btn in self.buttons:
            btn.Disable()
        self.stop.Show()
        self.table.Disable()
        self.Layout()
        def run():
            errors = []
            try:
                progress = lambda pid: wx.CallAfter(self.on_progress, pid)
                if kind == "references":
                    errors = update_references(self.folder, rows, self.cancel.is_set, progress)
                else:
                    try:
                        errors = update_prices(rows, self.settings, state, self.cancel.is_set, progress)
                    finally:
                        save_state(self.folder, state)
            except Exception as exc:
                log_crash("Library Manager update failed:\n" + traceback.format_exc())
                errors.append(f"Update stopped: {type(exc).__name__}")
            finally:
                wx.CallAfter(self.finish_update, errors, kind)
        self.worker = threading.Thread(target=run, daemon=True)
        self.worker.start()

    def on_progress(self, pid):
        if not self:
            return
        self.progress_count += 1
        self.info.SetLabel(f"Processing {self.progress_count}/{self.progress_total}")

    def finish_update(self, errors, kind):
        if not self:
            return
        self.worker = None
        if self.close_requested:
            self.EndModal(wx.ID_CLOSE)
            return
        for btn in self.buttons:
            btn.Enable()
        self.stop.Hide()
        self.info.Hide()
        self.table.Enable()
        self.refresh()
        self.Layout()
        if errors:
            message = ("Some references could not be downloaded." if kind == "references" else
                       "Some prices could not be updated. Previous prices were kept. Double-click a row for the reason.")
            remaining = f"\n+ {len(errors) - 3} more" if len(errors) > 3 else ""
            wx.MessageBox(message + "\n" +
                          "\n".join(errors[:3]) + remaining, "Library Manager", wx.OK | wx.ICON_WARNING, self)

    def delete(self, event):
        if not self.flush_quantities():
            return
        rows = self.selected()
        if not rows:
            wx.MessageBox("Check the components to delete.", "Delete checked", wx.OK, self)
            return
        names = {r["name"] for r in rows}
        refs = project_references(self.project, names)
        message = f"Delete {len(names)} symbol(s) from this library? A backup will be created."
        if refs:
            message += "\nSelected symbols may be used in project files:\n" + "\n".join(refs[:8])
        dlg = wx.MessageDialog(self, message, "Delete checked", wx.YES_NO | wx.NO_DEFAULT | wx.ICON_WARNING)
        try:
            if dlg.ShowModal() != wx.ID_YES:
                return
        finally:
            dlg.Destroy()
        remove = wx.MessageBox("Also remove footprints no longer used by any symbol in this library?\n"
                               "3D models will be retained.", "Footprints", wx.YES_NO | wx.NO_DEFAULT, self) == wx.YES
        try:
            backup = delete_symbols(self.folder, names, remove, self.project)
            self.refresh()
            wx.MessageBox(f"Backup saved to:\n{backup}", "Library Manager", wx.OK, self)
        except (OSError, ValueError, IndexError) as exc:
            wx.MessageBox(f"Deletion could not be completed. Check the backup folder.\n{exc}",
                          "Library Manager", wx.OK | wx.ICON_WARNING, self)

    def on_close(self, event):
        if not self.flush_quantities() and event.CanVeto():
            event.Veto()
            return
        if self.worker is not None and event.CanVeto():
            self.close_requested = True
            self.cancel.set()
            self.info.SetLabel("Stopping price update. Please wait.")
            event.Veto()
            return
        if self.IsModal():
            self.EndModal(wx.ID_CLOSE)
        else:
            event.Skip()
