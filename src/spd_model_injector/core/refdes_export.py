from __future__ import annotations

import os
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Sequence
from zipfile import ZIP_DEFLATED, ZipFile

from openpyxl import Workbook
from openpyxl.writer.excel import ExcelWriter

from spd_model_injector.core.spd import RefDesRecord, _ensure_output_is_not_source


def export_refdes_xlsx(
    path: str | Path, records: Sequence[RefDesRecord], *, source_path: str | Path | None = None
) -> None:
    output = Path(path)
    source = Path(source_path) if source_path is not None else None
    if source is not None:
        _ensure_output_is_not_source(source, output)
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "RefDes"
    sheet.append(["Component", "RefDes Name", "Activation Status", "Net Name"])
    for row, record in enumerate(records, start=2):
        values = (record.component_name, record.refdes_name, record.activation_status, record.net_name)
        for column, value in enumerate(values, start=1):
            # SPD identifiers beginning with "=" must remain literal text in Excel.
            sheet.cell(row, column, value).data_type = "s"
    temporary = None
    try:
        with NamedTemporaryFile(dir=output.parent, prefix=".refdes-", suffix=".tmp", delete=False) as stream:
            temporary = Path(stream.name)
            # Close the ZIP before the temporary file even if a worksheet write fails.
            with ZipFile(stream, "w", ZIP_DEFLATED) as archive:
                ExcelWriter(workbook, archive).write_data()
            stream.flush()
            os.fsync(stream.fileno())
        if source is not None:
            _ensure_output_is_not_source(source, output)
        os.replace(temporary, output)
    finally:
        workbook.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
