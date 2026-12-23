"""Trusted in-container UNO entry point: explicitly recalculate before export."""

import time

import uno
from com.sun.star.beans import PropertyValue


def prop(name, value):
    p = PropertyValue()
    p.Name = name
    p.Value = value
    return p


local = uno.getComponentContext()
resolver = local.ServiceManager.createInstanceWithContext("com.sun.star.bridge.UnoUrlResolver", local)
CONTEXT = None
for _ in range(100):
    try:
        CONTEXT = resolver.resolve("uno:socket,host=127.0.0.1,port=2002;urp;StarOffice.ComponentContext")
        break
    except Exception:
        time.sleep(0.1)
if CONTEXT is None:
    raise RuntimeError("Calc service did not start")
desktop = CONTEXT.ServiceManager.createInstanceWithContext("com.sun.star.frame.Desktop", CONTEXT)
options = (
    prop("Hidden", True),
    prop("ReadOnly", True),
    prop("UpdateDocMode", uno.getConstantByName("com.sun.star.document.UpdateDocMode.NO_UPDATE")),
    prop("MacroExecutionMode", uno.getConstantByName("com.sun.star.document.MacroExecMode.NEVER_EXECUTE")),
)
doc = desktop.loadComponentFromURL("file:///input/deck.xlsx", "_blank", 0, options)
if doc is None or not doc.supportsService("com.sun.star.sheet.SpreadsheetDocument"):
    raise RuntimeError("Input is not a Calc spreadsheet")
try:
    doc.calculateAll()
    doc.storeAsURL("file:///output/deck.xlsx", (prop("FilterName", "Calc MS Excel 2007 XML"), prop("Overwrite", True)))
finally:
    doc.close(True)
