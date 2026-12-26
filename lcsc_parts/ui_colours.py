import wx


def blend(base, tint, weight):
    return wx.Colour(*(round(a * (1 - weight) + b * weight)
                       for a, b in zip((base.Red(), base.Green(), base.Blue()), tint)))


def palette():
    base = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOW)
    ink = wx.SystemSettings.GetColour(wx.SYS_COLOUR_WINDOWTEXT)
    neutral = (ink.Red(), ink.Green(), ink.Blue())
    return {"base": base, "stripe": blend(base, neutral, .045), "header": blend(base, neutral, .09),
            "selected": blend(base, (65, 145, 225), .23),
            "selected_alt": blend(base, (65, 145, 225), .29), "panel": blend(base, neutral, .055)}
