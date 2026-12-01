"""Render a tailored resume to PDF + DOCX and force it onto ONE page.

Trim order when it overflows: lowest-relevance bullets of older roles -> extra projects ->
skill categories with zero JD matches -> spacing/font (never below 9.5pt).
"""
import copy
import io
import re
from pathlib import Path

from docx import Document
from docx.enum.text import WD_TAB_ALIGNMENT
from docx.shared import Inches, Pt
from jinja2 import Environment, FileSystemLoader

from .config import OUTPUT, ROOT

_env = Environment(loader=FileSystemLoader(ROOT / "templates"), autoescape=True)


def _contact_line(c: dict) -> str:
    return "  |  ".join(v for k in ("email", "phone", "location", "linkedin", "github", "portfolio")
                        if (v := (c or {}).get(k)) and "TODO" not in str(v))


FONT_DIR = Path(__file__).parent / "fonts"
MM_PER_PT = 0.3528


def html(r: dict, font=10.5, margin=0.5) -> str:
    """HTML preview of the same layout (not used for the PDF)."""
    return _env.get_template("resume.html").render(r=r, font=font, margin=margin, contact_line=_contact_line(r["contact"]))


def _pdf(r: dict, font=10.5, margin_in=0.5) -> tuple[bytes, int]:
    """Pure-Python PDF (fpdf2): runs anywhere, including serverless. Single column, real text, ATS-safe."""
    from fpdf import FPDF

    m = margin_in * 25.4
    pdf = FPDF(format="A4", unit="mm")
    pdf.set_margins(m, m, m)
    pdf.set_auto_page_break(True, margin=m)
    for style, f in (("", "Regular"), ("B", "Bold"), ("I", "Italic"), ("BI", "BoldItalic")):
        pdf.add_font("Sans", style, str(FONT_DIR / f"LiberationSans-{f}.ttf"))
    pdf.set_title(f"{r.get('name', '')} Resume")
    pdf.set_author(r.get("name", ""))
    pdf.add_page()
    W = pdf.w - 2 * m
    lh = lambda size: size * MM_PER_PT * 1.28

    def text(t, size=font, style="", ln=True):
        pdf.set_font("Sans", style, size)
        pdf.multi_cell(W, lh(size), t, align="L", new_x="LMARGIN", new_y="NEXT")

    def heading(t):
        pdf.ln(lh(font) * 0.45)
        pdf.set_font("Sans", "B", font + 1)
        pdf.cell(W, lh(font + 1), t.upper(), new_x="LMARGIN", new_y="NEXT")
        y = pdf.get_y()
        pdf.set_line_width(0.3)
        pdf.line(m, y, m + W, y)
        pdf.ln(lh(font) * 0.2)

    def row(left, right):
        pdf.set_font("Sans", "B", font)
        rw = pdf.get_string_width(right) + 2
        y = pdf.get_y()
        pdf.multi_cell(W - rw, lh(font), left, align="L", new_x="LMARGIN", new_y="NEXT")
        y2 = pdf.get_y()
        pdf.set_xy(m + W - rw, y)
        pdf.cell(rw, lh(font), right, align="R")
        pdf.set_xy(m, y2)

    def rich(parts):
        """[(style, text), ...] wrapped as one paragraph."""
        for style, t in parts:
            pdf.set_font("Sans", style, font)
            pdf.write(lh(font), t)
        pdf.ln(lh(font))

    def bullet(t):
        pdf.set_font("Sans", "", font)
        ind = 4.2
        y = pdf.get_y()
        pdf.set_x(m + 1.2)
        pdf.cell(ind - 1.2, lh(font), "•")
        pdf.set_xy(m + ind, y)
        pdf.multi_cell(W - ind, lh(font), t, align="L", new_x="LMARGIN", new_y="NEXT")

    text(r["name"], font + 7, "B")
    text(r["headline"], font + 1, "B")
    cl = _contact_line(r["contact"])
    if cl:
        text(cl.replace("  |  ", " | "))
    heading("Summary")
    text(r["summary"])
    heading("Experience")
    for e in r["experience"]:
        if not e["bullets"]:
            continue
        dates = " – ".join(str(x) for x in (e.get("start"), e.get("end")) if x)
        row(f"{e['title']}, {e['company']}", dates)
        for b in e["bullets"]:
            bullet(b["text"])
        pdf.ln(lh(font) * 0.25)
    if r["projects"]:
        heading("Projects")
        for pr in r["projects"]:
            tech = f" ({', '.join(pr['tech'])})" if pr.get("tech") else ""
            rich([("B", pr["name"]), ("", f"{tech}: {pr['text']}")])
    heading("Skills")
    for cat, items in r["skills"].items():
        if items:
            rich([("B", f"{cat}: "), ("", ", ".join(items))])
    if r.get("education"):
        heading("Education")
        for ed in r["education"]:
            row(", ".join(x for x in (ed.get("degree"), ed.get("school")) if x), str(ed.get("year") or ""))
    if r.get("certifications"):
        heading("Certifications")
        for c in r["certifications"]:
            text(str(c))
    if r.get("show_languages") and r.get("languages"):
        heading("Languages")
        text(", ".join(r["languages"]))
    return bytes(pdf.output()), pdf.page_no()


def _trim_once(r: dict, kw_has) -> bool:
    """Remove the single least valuable item. Returns False if nothing left to trim."""
    # 1) older roles: drop lowest-weight bullet, keep at least 1 per role (first role keeps 3)
    cands = []
    for i, e in enumerate(r["experience"]):
        floor = 3 if i == 0 else 1
        if len(e["bullets"]) > floor:
            b = min(e["bullets"], key=lambda b: b.get("w", 0))
            cands.append((b.get("w", 0) + (0.6 if i == 0 else 0), i, b))
    # 2) projects beyond the top 2 compete on the same scale
    if len(r["projects"]) > 2:
        pr = min(r["projects"], key=lambda p: p.get("w", 0))
        cands.append((pr.get("w", 0) + 0.3, "proj", pr))
    if cands:
        _, where, item = min(cands, key=lambda c: c[0])
        if where == "proj":
            r["projects"].remove(item)
        else:
            r["experience"][where]["bullets"].remove(item)
        return True
    # 3) skill categories with no JD match
    for cat in reversed(list(r["skills"])):
        if not any(kw_has(s) for s in r["skills"][cat]) and len(r["skills"]) > 3:
            del r["skills"][cat]
            return True
    # 4) down to 2 projects -> 1
    if len(r["projects"]) > 1:
        r["projects"].pop()
        return True
    return False


def one_page(r: dict, kw_has, slug: str, out_dir: Path = OUTPUT) -> dict:
    """Returns {'resume': final_resume, 'pdf': path, 'docx': path, 'font': f, 'trimmed': n, 'pages': 1}."""
    r = copy.deepcopy(r)
    trimmed, font, margin = 0, 10.5, 0.5
    pdf, pages = _pdf(r, font, margin)
    while pages > 1:
        if font > 10.0:              # cheap first: a touch smaller
            font -= 0.25
        elif _trim_once(r, kw_has):
            trimmed += 1
        elif font > 9.5:
            font -= 0.25
        elif margin > 0.4:
            margin -= 0.05
        else:
            break
        pdf, pages = _pdf(r, font, margin)
    safe = re.sub(r"[^a-z0-9]+", "_", slug.lower()).strip("_")[:60] or "resume"
    who = re.sub(r"[^A-Za-z0-9]+", "_", r.get("name") or "Resume").strip("_") or "Resume"
    out_dir.mkdir(parents=True, exist_ok=True)
    base = f"{who}_{safe}"
    pdf_path = out_dir / f"{base}.pdf"
    pdf_path.write_bytes(pdf)
    docx_path = out_dir / f"{base}.docx"
    docx(r, docx_path, font)
    return {"resume": r, "pdf": str(pdf_path), "docx": str(docx_path), "font": font,
            "trimmed": trimmed, "pages": pages}


def docx(r: dict, path: Path, font=10.5):
    d = Document()
    for s in d.sections:
        s.top_margin = s.bottom_margin = Inches(0.5)
        s.left_margin = s.right_margin = Inches(0.55)
    st = d.styles["Normal"]
    st.font.name, st.font.size = "Arial", Pt(font)
    st.paragraph_format.space_after = Pt(1)
    st.paragraph_format.space_before = Pt(0)
    width = d.sections[0].page_width - d.sections[0].left_margin - d.sections[0].right_margin

    def para(text="", bold=False, size=None, italic=False):
        p = d.add_paragraph()
        run = p.add_run(text)
        run.bold, run.italic = bold, italic
        if size:
            run.font.size = Pt(size)
        return p

    def heading(t):
        p = para(t.upper(), bold=True, size=font + 1)
        p.paragraph_format.space_before = Pt(5)
        # bottom border
        from docx.oxml import OxmlElement
        from docx.oxml.ns import qn
        pPr = p._p.get_or_add_pPr()
        bdr = OxmlElement("w:pBdr")
        b = OxmlElement("w:bottom")
        for k, v in (("w:val", "single"), ("w:sz", "6"), ("w:space", "1"), ("w:color", "111111")):
            b.set(qn(k), v)
        bdr.append(b)
        pPr.append(bdr)

    def row(left, right):
        p = d.add_paragraph()
        p.paragraph_format.tab_stops.add_tab_stop(width, WD_TAB_ALIGNMENT.RIGHT)
        run = p.add_run(f"{left}\t{right}")
        run.bold = True

    para(r["name"], bold=True, size=font + 7)
    para(r["headline"], bold=True, size=font + 1)
    para(_contact_line(r["contact"]))
    heading("Summary")
    para(r["summary"])
    heading("Experience")
    for e in r["experience"]:
        if not e["bullets"]:
            continue
        row(f"{e['title']}, {e['company']}", f"{e['start']} – {e['end']}")
        for b in e["bullets"]:
            d.add_paragraph(b["text"], style="List Bullet")
    if r["projects"]:
        heading("Projects")
        for pr in r["projects"]:
            p = d.add_paragraph()
            p.add_run(pr["name"]).bold = True
            p.add_run(f" ({', '.join(pr['tech'])}): {pr['text']}")
    heading("Skills")
    for cat, items in r["skills"].items():
        if items:
            p = d.add_paragraph()
            p.add_run(f"{cat}: ").bold = True
            p.add_run(", ".join(items))
    heading("Education")
    for ed in r["education"]:
        row(f"{ed['degree']}, {ed['school']}", ed["year"])
    if r.get("certifications"):
        heading("Certifications")
        for c in r["certifications"]:
            para(c)
    if r.get("show_languages") and r.get("languages"):
        heading("Languages")
        para(", ".join(r["languages"]))
    d.save(path)
