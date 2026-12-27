"""Export utilities for reports and datasets."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape

import pandas as pd
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from config.runtime_preferences import require_legacy_configuration
from i18n import t
from utils import DataStoreError, get_logger

logger = get_logger(__name__)


def export_to_csv(frames: dict[str, pd.DataFrame], destination: Path) -> None:
    """Export daily summary dataset to CSV."""
    require_legacy_configuration()
    try:
        target = frames.get("resumen_diario", pd.DataFrame())
        target.to_csv(destination, index=False)
    except Exception as exc:
        logger.exception("CSV export failed: %s", exc)
        raise DataStoreError(f"No se pudo exportar CSV: {exc}") from exc


def export_to_excel(frames: dict[str, pd.DataFrame], destination: Path) -> None:
    """Export full report data to Excel workbook."""
    require_legacy_configuration()
    try:
        with pd.ExcelWriter(destination, engine="openpyxl") as writer:
            for sheet_name, frame in frames.items():
                frame.to_excel(writer, sheet_name=sheet_name[:31], index=False)
    except Exception as exc:
        logger.exception("Excel export failed: %s", exc)
        raise DataStoreError(f"No se pudo exportar Excel: {exc}") from exc


def export_to_png(frames: dict[str, pd.DataFrame], destination: Path) -> None:
    """Export weekly voice trend chart as PNG."""
    require_legacy_configuration()
    try:
        _render_png(frames, destination)
    except Exception as exc:
        logger.exception("PNG export failed: %s", exc)
        raise DataStoreError(f"No se pudo exportar PNG: {exc}") from exc


def _render_png(frames: dict[str, pd.DataFrame], destination: Path | BytesIO) -> None:
    """Write a chart to an explicit stream or legacy file, without logging failures."""
    weekly = frames.get("voz_semanal", pd.DataFrame()).copy()
    fig = Figure(figsize=(10, 5), dpi=120)
    FigureCanvasAgg(fig)
    try:
        ax = fig.subplots()
        if weekly.empty:
            ax.text(0.5, 0.5, t("export.png.no_data"), ha="center", va="center")
            ax.set_axis_off()
        else:
            weekly = weekly.sort_values("week_start")
            ax.plot(weekly["week_start"], weekly["pitch_mean_hz"], marker="o", color="#2c5f7a")
            ax.set_title(t("export.png.title"))
            ax.set_xlabel(t("export.png.xlabel"))
            ax.set_ylabel(t("export.png.ylabel"))
            ax.tick_params(axis="x", rotation=45)
            ax.grid(alpha=0.2)
        fig.tight_layout()
        fig.savefig(destination, format="png")
    finally:
        fig.clear()


def export_to_pdf(
    frames: dict[str, pd.DataFrame],
    destination: Path,
    profile_name: str | None = None,
) -> None:
    """Export a compact weekly PDF report."""
    require_legacy_configuration()
    try:
        _render_pdf(frames, destination, profile_name)
    except Exception as exc:
        logger.exception("PDF export failed: %s", exc)
        raise DataStoreError(f"No se pudo exportar PDF: {exc}") from exc


def _render_pdf(
    frames: dict[str, pd.DataFrame],
    destination: Path | BytesIO,
    profile_name: str | None,
) -> None:
    """Write a report to an explicit stream or legacy file, without logging failures."""
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
        from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
    except Exception as exc:
        raise DataStoreError("La libreria reportlab es necesaria para exportar PDF.") from exc

    weekly = frames.get("voz_semanal", pd.DataFrame())
    medication = frames.get("medicacion", pd.DataFrame())
    visits = frames.get("visitas", pd.DataFrame())

    doc = SimpleDocTemplate(
        str(destination) if isinstance(destination, Path) else destination, pagesize=A4,
    )
    # SimpleDocTemplate uses 6-point padding on each side of its frame.
    content_width = doc.width - 12
    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "TitleCustom",
        parent=styles["Title"],
        fontName="Helvetica-Bold",
        fontSize=18,
        textColor=colors.HexColor("#1f3d52"),
        spaceAfter=14,
    )
    story: list[Any] = []

    who = profile_name.strip() if profile_name else t("export.pdf.default_user")
    story.append(Paragraph(t("export.pdf.title", name=escape(who)), title_style))
    story.append(Spacer(1, 12))

    story.append(Paragraph(t("export.pdf.section_voice"), styles["Heading3"]))
    story.extend(_table_or_empty_message(weekly, max_rows=8, section="voice", width=content_width))
    story.append(Spacer(1, 10))

    story.append(Paragraph(t("export.pdf.section_medication"), styles["Heading3"]))
    story.extend(
        _table_or_empty_message(medication, max_rows=10, section="medication", width=content_width)
    )
    story.append(Spacer(1, 10))

    story.append(Paragraph(t("export.pdf.section_visits"), styles["Heading3"]))
    story.extend(
        _table_or_empty_message(visits, max_rows=10, section="visits", width=content_width)
    )

    story.append(Spacer(1, 14))
    story.append(Paragraph(t("export.pdf.section_chart"), styles["Heading3"]))
    chart_img = _build_tone_chart_image(weekly)
    if chart_img is not None:
        from reportlab.platypus import Image as RlImage

        story.append(RlImage(chart_img, width=content_width, height=content_width * 240 / 450))
    else:
        story.append(Paragraph(t("export.table.no_data"), styles["Italic"]))

    doc.build(story)


def _build_tone_chart_image(weekly: pd.DataFrame) -> BytesIO | None:
    """Build tone evolution chart as PNG bytes for PDF embedding."""
    if weekly.empty:
        return None
    weekly = weekly.sort_values("week_start").copy()
    fig = Figure(figsize=(6, 3.2), dpi=100)
    FigureCanvasAgg(fig)
    try:
        ax = fig.subplots()
        ax.plot(weekly["week_start"], weekly["pitch_mean_hz"], marker="o", color="#2c5f7a")
        ax.set_title(t("export.png.title"))
        ax.set_xlabel(t("export.png.xlabel"))
        ax.set_ylabel(t("export.png.ylabel"))
        ax.tick_params(axis="x", rotation=45)
        ax.grid(alpha=0.2)
        fig.tight_layout()
        buf = BytesIO()
        fig.savefig(buf, format="png", dpi=100)
        buf.seek(0)
        return buf
    finally:
        fig.clear()


def _prepare_pdf_table(frame: pd.DataFrame, section: str) -> pd.DataFrame:
    """Prepare dataframe for PDF: drop cols, rename, round, replace nan."""
    df = frame.copy()
    drop_cols = {"id", "created_at", "taken", "completed"}
    for c in drop_cols:
        if c in df.columns:
            df = df.drop(columns=[c])

    if section == "voice":
        rename = {
            "week_start": "Semana",
            "samples": "N",
            "pitch_mean_hz": "Pitch (Hz)",
            "pitch_min_hz": "Min",
            "pitch_max_hz": "Max",
            "pitch_std_hz": "σ",
            "energy_rms": "Energía",
            "mood_happy": "Feliz",
            "mood_sad": "Triste",
            "mood_angry": "Enfado",
        }
        df = df.rename(columns={k: v for k, v in rename.items() if k in df.columns})
        for col in df.select_dtypes(include=["number"]).columns:
            df[col] = df[col].round(1)
    elif section == "medication":
        rename = {"date": "Fecha", "hour": "Hora", "dose": "Dosis", "notes": "Notas"}
        df = df.rename(columns={k: v for k, v in rename.items() if k in df.columns})
    elif section == "visits":
        rename = {
            "date": "Fecha",
            "visit_type": "Tipo",
            "next_visit_date": "Próx.",
            "notes": "Notas",
        }
        df = df.rename(columns={k: v for k, v in rename.items() if k in df.columns})

    df = df.fillna("Ninguna")
    return df


def _table_or_empty_message(
    frame: pd.DataFrame, max_rows: int, section: str, *, width: float,
) -> list[Any]:
    """Build reportlab elements for a dataframe section."""
    from reportlab.lib import colors
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.platypus import Paragraph, Table, TableStyle

    styles = getSampleStyleSheet()
    if frame.empty:
        return [Paragraph(t("export.table.no_data"), styles["Italic"])]

    subset = _prepare_pdf_table(frame.head(max_rows), section)
    cols = [str(column) for column in subset.columns]
    values = subset.astype(str).values.tolist()
    # Cap the influence of long cells on width, then wrap all text within
    # the printable frame. Notes may span multiple pages; never truncate them.
    weights = [
        max(8, min(32, max(len(col), *(len(record[index]) for record in values))))
        for index, col in enumerate(cols)
    ]
    total_weight = sum(weights)
    col_widths = [width * weight / total_weight for weight in weights]
    cell_style = ParagraphStyle(
        "ReportCell", parent=styles["Normal"], fontName="Helvetica",
        fontSize=8, leading=10, splitLongWords=True,
    )
    header_style = ParagraphStyle(
        "ReportHeader", parent=cell_style, fontName="Helvetica-Bold",
        textColor=colors.HexColor("#1f3d52"),
    )

    def literal_cell(value: str, style: ParagraphStyle) -> Paragraph:
        # ReportLab interprets Paragraph markup: escape every user value,
        # retaining only our own line-break markers.
        text = escape(value.replace("\r\n", "\n").replace("\r", "\n"))
        return Paragraph(text.replace("\n", "<br/>"), style)

    data = [[literal_cell(column, header_style) for column in cols]]
    data.extend([literal_cell(value, cell_style) for value in record] for record in values)
    table = Table(data, colWidths=col_widths, repeatRows=1, splitByRow=1, splitInRow=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#e9f0f5")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#1f3d52")),
                ("GRID", (0, 0), (-1, -1), 0.25, colors.grey),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTSIZE", (0, 0), (-1, -1), 8),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 3),
                ("RIGHTPADDING", (0, 0), (-1, -1), 3),
            ]
        )
    )
    return [table]
