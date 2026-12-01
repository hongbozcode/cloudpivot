import json
import subprocess
import sys
from pathlib import Path
from time import monotonic, sleep

import uno
from com.sun.star.connection import NoConnectException


def properties(**values):
    result = []
    for name, value in values.items():
        item = uno.createUnoStruct('com.sun.star.beans.PropertyValue')
        item.Name = name
        item.Value = value
        result.append(item)
    return tuple(result)


def office_context(process):
    local = uno.getComponentContext()
    resolver = local.ServiceManager.createInstanceWithContext('com.sun.star.bridge.UnoUrlResolver', local)
    deadline = monotonic() + 10
    while process.poll() is None and monotonic() < deadline:
        try:
            return resolver.resolve('uno:pipe,name=cloudpivot-render;urp;StarOffice.ComponentContext')
        except NoConnectException:
            sleep(0.1)
    raise RuntimeError('LibreOffice did not start')


def export_chart(context, sheet, target: Path, index: int) -> dict:
    names = set(sheet.getCharts().getElementNames())
    draw_page = sheet.getDrawPage()
    shapes = (draw_page.getByIndex(i) for i in range(draw_page.getCount()))
    charts = [shape for shape in shapes if shape.getShapeType() == 'com.sun.star.drawing.OLE2Shape'
              and shape.PersistName in names]
    if index >= len(charts):
        return {'missing': True}
    shape = charts[index]
    size = shape.getSize()
    scale = 1200 / max(size.Width, size.Height, 1)
    exporter = context.ServiceManager.createInstanceWithContext('com.sun.star.drawing.GraphicExportFilter', context)
    exporter.setSourceDocument(shape)
    if not exporter.filter(properties(
        URL=target.as_uri(), MediaType='image/png',
        FilterData=uno.Any('[]com.sun.star.beans.PropertyValue', properties(
            PixelWidth=max(1, round(size.Width * scale)), PixelHeight=max(1, round(size.Height * scale)),
        )),
    )):
        raise RuntimeError('Could not export chart')
    return {'count': len(charts)}


def export_document(context, document, source: Path, target: Path, view: str, sheet_index: int, index: int) -> dict:
    options = ()
    if source.suffix == '.xlsx':
        sheets = document.getSheets()
        sheet = sheets.getByIndex(sheet_index)
        if view == 'chart':
            return export_chart(context, sheet, target, index)
        if not sheet.getPrintAreas():
            return {'missing': True}
        # Keep other sheets available for formulas and charts while excluding them from print output.
        sheet.IsVisible = True
        for position in range(sheets.getCount()):
            if position != sheet_index:
                sheets.getByIndex(position).IsVisible = False
        filter_name = 'calc_pdf_Export'
    elif source.suffix == '.pptx':
        filter_name = 'impress_pdf_Export'
        options = properties(ExportHiddenSlides=True)
    else:
        filter_name = 'writer_pdf_Export'
    document.storeToURL(target.as_uri(), properties(
        FilterName=filter_name, FilterData=uno.Any('[]com.sun.star.beans.PropertyValue', options),
    ))
    return {}


def render(source: Path, target: Path, view: str, sheet: int, index: int) -> dict:
    with subprocess.Popen([
        'soffice', f'-env:UserInstallation={(target.parent / "profile").as_uri()}', '--headless',
        '--nologo', '--nodefault', '--norestore', '--nofirststartwizard',
        '--accept=pipe,name=cloudpivot-render;urp;StarOffice.ServiceManager',
    ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        desktop = None
        try:
            context = office_context(process)
            desktop = context.ServiceManager.createInstanceWithContext('com.sun.star.frame.Desktop', context)
            document = desktop.loadComponentFromURL(source.as_uri(), '_blank', 0, properties(
                Hidden=True,
                MacroExecutionMode=uno.Any('short', uno.getConstantByName('com.sun.star.document.MacroExecMode.NEVER_EXECUTE')),
                UpdateDocMode=uno.Any('short', uno.getConstantByName('com.sun.star.document.UpdateDocMode.NO_UPDATE')),
            ))
            if document is None:
                raise ValueError('Document could not be opened')
            try:
                return export_document(context, document, source, target, view, sheet, index)
            finally:
                document.dispose()
        finally:
            if desktop is not None:
                desktop.terminate()
            if process.poll() is None:
                process.terminate()


if __name__ == '__main__':
    _, source, target, view, sheet, index = sys.argv
    json.dump(render(Path(source), Path(target), view, int(sheet), int(index)), sys.stdout)
