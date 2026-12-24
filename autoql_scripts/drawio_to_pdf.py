#!/usr/bin/env python3
"""Convert a draw.io (.drawio / mxfile) diagram to a crisp vector PDF via LaTeX/TikZ.

Usage:
    python3 autoql_scripts/drawio_to_pdf.py <input.drawio> [output.pdf]
"""

from __future__ import annotations

import argparse
import html
from html.parser import HTMLParser
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET


PX_TO_PT = 0.75  # Standard 96 DPI CSS px -> 72 pt/in PDF pt


def parse_style(style_str: str) -> dict[str, str]:
    result: dict[str, str] = {}
    if not style_str:
        return result
    for part in style_str.split(";"):
        part = part.strip()
        if not part:
            continue
        if "=" in part:
            k, v = part.split("=", 1)
            result[k.strip()] = v.strip()
        else:
            result[part] = "1"
    return result


def parse_inline_css(css_str: str) -> dict[str, str]:
    out: dict[str, str] = {}
    if not css_str:
        return out
    for part in css_str.split(";"):
        part = part.strip()
        if ":" in part:
            k, v = part.split(":", 1)
            out[k.strip().lower()] = v.strip()
    return out


def parse_px(val: str | None) -> float | None:
    if not val:
        return None
    m = re.match(r"^\s*([-+]?[0-9]*\.?[0-9]+)\s*(px)?\s*$", val)
    return float(m.group(1)) if m else None


def normalize_hex(color: str | None) -> str | None:
    if not color or color.lower() == "none":
        return None
    c = color.strip().lstrip("#").upper()
    if len(c) == 3:
        c = "".join(ch * 2 for ch in c)
    if len(c) == 6 and all(ch in "0123456789ABCDEF" for ch in c):
        return c
    return None


def escape_latex(text: str, is_mono: bool = False) -> str:
    out: list[str] = []
    for ch in text:
        if ch == "\u00a0":
            out.append("~")
        elif ch == " " and is_mono:
            out.append(r"\ ")
        elif ch == "\\":
            out.append(r"\textbackslash{}")
        elif ch == "{":
            out.append(r"\{")
        elif ch == "}":
            out.append(r"\}")
        elif ch == "$":
            out.append(r"\$")
        elif ch == "&":
            out.append(r"\&")
        elif ch == "#":
            out.append(r"\#")
        elif ch == "%":
            out.append(r"\%")
        elif ch == "_":
            out.append(r"\_")
        elif ch == "^":
            out.append(r"\textasciicircum{}")
        elif ch == "~":
            out.append(r"\textasciitilde{}")
        elif ch == "-":
            out.append(r"-{}")
        elif ch == "'":
            out.append(r"\textquotesingle{}")
        elif ch == '"':
            out.append(r"\textquotedbl{}")
        elif ch == "✓":
            out.append(r"\ding{51}")
        elif ch == "✗":
            out.append(r"\ding{55}")
        elif ch == "•":
            out.append(r"\textbullet{}")
        elif ch == "→":
            out.append(r"$\rightarrow$")
        elif ch == "≠":
            out.append(r"$\neq$")
        elif ch == "∅":
            out.append(r"$\emptyset$")
        elif ch == "≤":
            out.append(r"$\leq$")
        elif ch == "∧":
            out.append(r"$\land$")
        elif ch == "⊆":
            out.append(r"$\subseteq$")
        elif ch == "⟨":
            out.append(r"$\langle$")
        elif ch == "⟩":
            out.append(r"$\rangle$")
        elif ch == "×":
            out.append(r"$\times$")
        else:
            out.append(ch)
    return "".join(out)


class DrawioHTMLToLatex(HTMLParser):
    """Convert draw.io cell HTML fragments into crisp LaTeX markup."""

    def __init__(self, base_font_px: float, base_is_mono: bool) -> None:
        super().__init__(convert_charrefs=False)
        self.base_font_px = base_font_px
        self.base_is_mono = base_is_mono
        self.fixed_line_height_px: float | None = None
        self.rel_line_height: float | None = None
        self.blocks: list[dict] = []
        self._stack: list[tuple[str, dict]] = []
        self._current_block: dict | None = None
        self._in_block_div = False
        self._mono_depth = 1 if base_is_mono else 0
        self._flat_tokens: list[str] = []
        self._has_nested_divs = False

    def _ensure_block(self, style: dict[str, str] | None = None) -> dict:
        if self._current_block is None:
            self._current_block = {"style": style or {}, "tokens": []}
            self.blocks.append(self._current_block)
        return self._current_block

    def _emit(self, tex: str) -> None:
        if self._current_block is not None:
            self._current_block["tokens"].append(tex)
        else:
            self._flat_tokens.append(tex)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if tag == "div":
            css = parse_inline_css(attr_map.get("style", ""))
            lh = css.get("line-height")
            if lh:
                if lh.endswith("px"):
                    self.fixed_line_height_px = parse_px(lh)
                else:
                    try:
                        self.rel_line_height = float(lh)
                    except ValueError:
                        pass
            is_inner = any(k in css for k in ("padding-left", "text-indent", "margin-bottom"))
            if is_inner:
                self._has_nested_divs = True
                self._current_block = {"style": css, "tokens": []}
                self.blocks.append(self._current_block)
                self._stack.append(("div_block", css))
            else:
                self._stack.append(("div_wrap", css))
        elif tag == "br":
            self._emit("<<BR>>")
        elif tag == "b" or tag == "strong":
            self._emit(r"{\bfseries ")
            self._stack.append((tag, {}))
        elif tag == "i" or tag == "em":
            self._emit(r"{\itshape ")
            self._stack.append((tag, {}))
        elif tag == "sub":
            self._emit(r"\textsubscript{")
            self._stack.append((tag, {}))
        elif tag == "sup":
            self._emit(r"\textsuperscript{")
            self._stack.append((tag, {}))
        elif tag == "font":
            closers = 0
            face = attr_map.get("face", "")
            color = normalize_hex(attr_map.get("color"))
            is_mono_tag = False
            if face and any(k in face.lower() for k in ("courier", "mono", "consolas")):
                self._emit(r"{\ttfamily ")
                closers += 1
                is_mono_tag = True
                self._mono_depth += 1
            if color:
                self._emit(rf"\textcolor[HTML]{{{color}}}{{")
                closers += 1
            self._stack.append(("font", {"closers": closers, "mono": is_mono_tag}))
        elif tag == "span":
            css = parse_inline_css(attr_map.get("style", ""))
            closers = 0
            if css.get("white-space", "").lower() == "nowrap":
                self._emit(r"\mbox{")
                closers += 1
            self._stack.append(("span", {"closers": closers}))

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in ("br", "hr", "img") or not self._stack:
            return
        top_tag, meta = self._stack.pop()
        if top_tag == "div_block":
            self._current_block = None
        elif top_tag == "div_wrap":
            pass
        elif top_tag in ("b", "strong", "i", "em", "sub", "sup"):
            self._emit("}")
        elif top_tag == "font":
            for _ in range(meta.get("closers", 0)):
                self._emit("}")
            if meta.get("mono"):
                self._mono_depth -= 1
        elif top_tag == "span":
            for _ in range(meta.get("closers", 0)):
                self._emit("}")

    def handle_data(self, data: str) -> None:
        if not data:
            return
        self._emit(escape_latex(data, is_mono=(self._mono_depth > 0)))

    def handle_entityref(self, name: str) -> None:
        ch = html.unescape(f"&{name};")
        self._emit(escape_latex(ch, is_mono=(self._mono_depth > 0)))

    def handle_charref(self, name: str) -> None:
        ch = html.unescape(f"&#{name};")
        self._emit(escape_latex(ch, is_mono=(self._mono_depth > 0)))

    def render_latex(self, inner_width_pt: float, align_cmd: str) -> str:
        font_pt = self.base_font_px * PX_TO_PT
        if self.fixed_line_height_px is not None:
            # Exact pixel-locked line boxes for code blocks aligned to highlight strips
            lh_pt = self.fixed_line_height_px * PX_TO_PT
            raw = "".join(self._flat_tokens)
            lines = raw.split("<<BR>>")
            box_lines = []
            # Center monospace x-height/cap-height vertically inside CSS line-height box
            cap_pt = font_pt * 0.62
            desc_pt = max((lh_pt - cap_pt) / 2.0, lh_pt * 0.22)
            strut = rf"\rule[-{desc_pt:.3f}pt]{{0pt}}{{{lh_pt:.3f}pt}}"
            for line in lines:
                content = line if line.strip() else r"\mbox{}"
                box_lines.append(rf"\hbox to {inner_width_pt:.3f}pt{{{strut}{content}\hfil}}")
            body = "\n".join(box_lines)
            return (
                rf"\fontsize{{{font_pt:.3f}pt}}{{{lh_pt:.3f}pt}}\selectfont"
                rf"\offinterlineskip\lineskip=0pt\lineskiplimit=-100pt"
                rf"\vbox{{{body}}}"
            )

        rel = self.rel_line_height if self.rel_line_height is not None else 1.24
        bs_pt = font_pt * rel

        if self._has_nested_divs and self.blocks:
            parts: list[str] = []
            for idx, blk in enumerate(self.blocks):
                css = blk["style"]
                pad_l = (parse_px(css.get("padding-left")) or 0.0) * PX_TO_PT
                t_ind = (parse_px(css.get("text-indent")) or 0.0) * PX_TO_PT
                mb = (parse_px(css.get("margin-bottom")) or 0.0) * PX_TO_PT
                txt = "".join(blk["tokens"]).replace("<<BR>>", r"\newline ")
                par_block = (
                    rf"{{\leftskip={pad_l:.3f}pt\parindent={t_ind:.3f}pt "
                    rf"{txt}\par}}"
                )
                if idx < len(self.blocks) - 1 and mb > 0:
                    par_block += rf"\vspace{{{mb:.3f}pt}}"
                parts.append(par_block)
            return (
                rf"\fontsize{{{font_pt:.3f}pt}}{{{bs_pt:.3f}pt}}\selectfont"
                rf"\begin{{minipage}}[t]{{{inner_width_pt:.3f}pt}}{align_cmd}"
                + "\n".join(parts)
                + r"\end{minipage}"
            )

        raw = "".join(self._flat_tokens).replace("<<BR>>", r"\\")
        return (
            rf"\fontsize{{{font_pt:.3f}pt}}{{{bs_pt:.3f}pt}}\selectfont "
            rf"{raw}"
        )


def convert_drawio_to_tikz(drawio_path: Path) -> str:
    tree = ET.parse(drawio_path)
    root = tree.getroot()
    model = root.find(".//mxGraphModel")
    if model is None:
        raise ValueError(f"No mxGraphModel found in {drawio_path}")

    cells = model.findall(".//root/mxCell")
    color_defs: dict[str, str] = {}

    def reg_color(hex_code: str | None) -> str | None:
        c = normalize_hex(hex_code)
        if not c:
            return None
        name = f"C{c}"
        color_defs[name] = c
        return name

    tikz_cmds: list[str] = []

    for cell in cells:
        cid = cell.attrib.get("id", "")
        if cid in ("0", "1"):
            continue
        style = parse_style(cell.attrib.get("style", ""))
        geom = cell.find("mxGeometry")
        if geom is None:
            continue

        is_edge = cell.attrib.get("edge") == "1"
        if is_edge:
            src = geom.find("mxPoint[@as='sourcePoint']")
            tgt = geom.find("mxPoint[@as='targetPoint']")
            if src is None or tgt is None:
                continue
            pts = [(float(src.attrib["x"]) * PX_TO_PT, float(src.attrib["y"]) * PX_TO_PT)]
            arr = geom.find("Array[@as='points']")
            if arr is not None:
                for p in arr.findall("mxPoint"):
                    pts.append((float(p.attrib["x"]) * PX_TO_PT, float(p.attrib["y"]) * PX_TO_PT))
            pts.append((float(tgt.attrib["x"]) * PX_TO_PT, float(tgt.attrib["y"]) * PX_TO_PT))

            sc = reg_color(style.get("strokeColor", "#000000")) or "C000000"
            sw = float(style.get("strokeWidth", "1")) * PX_TO_PT
            end_arrow = style.get("endArrow", "classic")
            end_size = float(style.get("endSize", "6")) * PX_TO_PT
            draw_opts = []
            if end_arrow == "none":
                draw_opts.append("-")
            else:
                draw_opts.append(f"-{{Stealth[length={end_size*1.45:.2f}pt,width={end_size*1.25:.2f}pt]}}")
            draw_opts.append(f"draw={sc}")
            draw_opts.append(f"line width={sw:.3f}pt")
            if style.get("dashed") == "1":
                draw_opts.append("dash pattern=on 3.5pt off 2.5pt")
            if style.get("rounded") == "1" and len(pts) > 2:
                draw_opts.append("rounded corners=4pt")
            coord_str = " -- ".join(f"({px:.3f}pt, {-py:.3f}pt)" for px, py in pts)
            tikz_cmds.append(rf"\draw[{', '.join(draw_opts)}] {coord_str};")
            continue

        # Vertex
        x = float(geom.attrib.get("x", "0")) * PX_TO_PT
        y = float(geom.attrib.get("y", "0")) * PX_TO_PT
        w = float(geom.attrib.get("width", "0")) * PX_TO_PT
        h = float(geom.attrib.get("height", "0")) * PX_TO_PT

        fill_c = reg_color(style.get("fillColor"))
        stroke_c = reg_color(style.get("strokeColor"))
        sw = float(style.get("strokeWidth", "1")) * PX_TO_PT
        shape = style.get("shape", "")
        rounded = style.get("rounded") == "1"
        arc_size = float(style.get("arcSize", "15")) if rounded else 0.0

        # 1. Draw shape background / border (TikZ +y is upward, so invert y -> -y)
        if shape == "triangle" and style.get("direction") == "north":
            opts = ["rounded corners=1.2pt"]
            if fill_c:
                opts.append(f"fill={fill_c}")
            if stroke_c:
                opts.append(f"draw={stroke_c}")
                opts.append(f"line width={sw:.3f}pt")
                if style.get("dashed") == "1":
                    opts.append("dash pattern=on 4pt off 3pt")
            else:
                opts.append("draw=none")
            top_x = x + w / 2.0
            tikz_cmds.append(
                rf"\path[{', '.join(opts)}] "
                rf"({top_x:.3f}pt, {-y:.3f}pt) -- ({x + w:.3f}pt, {-(y + h):.3f}pt) "
                rf"-- ({x:.3f}pt, {-(y + h):.3f}pt) -- cycle;"
            )
        elif fill_c or stroke_c:
            opts = []
            if fill_c:
                opts.append(f"fill={fill_c}")
            if stroke_c:
                opts.append(f"draw={stroke_c}")
                opts.append(f"line width={sw:.3f}pt")
                if style.get("dashed") == "1":
                    opts.append("dash pattern=on 4pt off 3pt")
            else:
                opts.append("draw=none")
            if rounded and arc_size > 0:
                r = min(w, h) * (arc_size / 100.0)
                r = min(r, min(w, h) / 2.0)
                opts.append(f"rounded corners={r:.3f}pt")
            tikz_cmds.append(
                rf"\path[{', '.join(opts)}] "
                rf"({x:.3f}pt, {-y:.3f}pt) rectangle ({x + w:.3f}pt, {-(y + h):.3f}pt);"
            )

        # 2. Draw text content if present
        raw_val = cell.attrib.get("value", "")
        if not raw_val:
            continue

        font_px = float(style.get("fontSize", "12"))
        font_family = style.get("fontFamily", "Helvetica")
        is_mono = any(k in font_family.lower() for k in ("courier", "mono", "consolas"))
        font_style = int(style.get("fontStyle", "0"))
        is_bold = bool(font_style & 1)
        is_italic = bool(font_style & 2)
        text_c = reg_color(style.get("fontColor", "#000000")) or "C000000"

        align = style.get("align", "center")
        valign = style.get("verticalAlign", "middle")

        sp_left = float(style.get("spacingLeft", "4" if align == "left" else "2")) * PX_TO_PT
        sp_right = float(style.get("spacingRight", "4" if align == "left" else "2")) * PX_TO_PT
        sp_top = float(style.get("spacingTop", "2")) * PX_TO_PT
        sp_bottom = float(style.get("spacingBottom", "2")) * PX_TO_PT

        if shape == "triangle":
            font_pt = font_px * PX_TO_PT
            tx = x + w / 2.0
            ty = y + h * 0.65
            tikz_cmds.append(
                rf"\node[anchor=center, inner sep=0pt, text={text_c}] at ({tx:.3f}pt, {-ty:.3f}pt) "
                rf"{{\sffamily\bfseries\fontsize{{{font_pt:.3f}pt}}{{{font_pt:.3f}pt}}\selectfont !}};"
            )
            continue

        parser = DrawioHTMLToLatex(base_font_px=font_px, base_is_mono=is_mono)
        parser.feed(raw_val)
        parser.close()

        inner_w = max(w - sp_left - sp_right, 10.0)
        align_cmd = {
            "left": r"\raggedright ",
            "right": r"\raggedleft ",
            "center": r"\centering ",
        }.get(align, r"\centering ")

        latex_content = parser.render_latex(inner_w, align_cmd)

        fam_cmd = r"\ttfamily " if is_mono else r"\sffamily "
        wt_cmd = r"\bfseries " if is_bold else ""
        it_cmd = r"\itshape " if is_italic else ""

        if valign == "top":
            anchor = {"left": "north west", "right": "north east", "center": "north"}.get(align, "north west")
            nx = x + sp_left if align == "left" else (x + w - sp_right if align == "right" else x + w / 2.0)
            ny = y + sp_top
        elif valign == "bottom":
            anchor = {"left": "south west", "right": "south east", "center": "south"}.get(align, "south west")
            nx = x + sp_left if align == "left" else (x + w - sp_right if align == "right" else x + w / 2.0)
            ny = y + h - sp_bottom
        else:
            anchor = {"left": "west", "right": "east", "center": "center"}.get(align, "center")
            nx = x + sp_left if align == "left" else (x + w - sp_right if align == "right" else x + w / 2.0)
            ny = y + h / 2.0

        tikz_align = {"left": "left", "right": "right", "center": "center"}.get(align, "center")
        use_text_width = (parser.fixed_line_height_px is None) and (not parser._has_nested_divs)
        tw_opt = ""
        if use_text_width:
            if align != "center" or "<br" in raw_val.lower() or len(raw_val) > 45:
                tw_opt = f", text width={inner_w:.3f}pt, align={tikz_align}"
            else:
                tw_opt = f", align={tikz_align}"

        tikz_cmds.append(
            rf"\node[anchor={anchor}, inner sep=0pt, outer sep=0pt, text={text_c}{tw_opt}] "
            rf"at ({nx:.3f}pt, {-ny:.3f}pt) {{{fam_cmd}{wt_cmd}{it_cmd}{latex_content}}};"
        )

    color_block = "\n".join(
        rf"\definecolor{{{name}}}{{HTML}}{{{hx}}}" for name, hx in sorted(color_defs.items())
    )
    body_block = "\n".join("  " + cmd for cmd in tikz_cmds)

    tex_doc = rf"""\documentclass[tikz,border=2pt]{{standalone}}
\usepackage[T1]{{fontenc}}
\usepackage[utf8]{{inputenc}}
\usepackage{{textcomp}}
\usepackage[scaled=1.0]{{helvet}}
\usepackage{{courier}}
\usepackage{{pifont}}
\usepackage{{xcolor}}
\usetikzlibrary{{arrows.meta}}
\renewcommand{{\familydefault}}{{\sfdefault}}
{color_block}
\begin{{document}}
\begin{{tikzpicture}}
{body_block}
\end{{tikzpicture}}
\end{{document}}
"""
    return tex_doc


def compile_tikz_to_pdf(tex_source: str, output_pdf: Path) -> None:
    with tempfile.TemporaryDirectory(prefix="drawio_pdf_") as tmpdir:
        tmp = Path(tmpdir)
        tex_file = tmp / "diagram.tex"
        tex_file.write_text(tex_source, encoding="utf-8")
        proc = subprocess.run(
            ["pdflatex", "-interaction=nonstopmode", "-halt-on-error", "diagram.tex"],
            cwd=tmp,
            capture_output=True,
            text=True,
        )
        pdf_file = tmp / "diagram.pdf"
        if proc.returncode != 0 or not pdf_file.exists():
            sys.stderr.write(proc.stdout[-3000:] + "\n" + proc.stderr[-1000:] + "\n")
            raise RuntimeError(f"pdflatex failed with exit code {proc.returncode}")
        output_pdf.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(pdf_file, output_pdf)


def main() -> int:
    parser = argparse.ArgumentParser(description="Export a .drawio diagram to a crisp vector PDF.")
    parser.add_argument("input_drawio", type=Path, help="Path to .drawio source file")
    parser.add_argument("output_pdf", type=Path, nargs="?", help="Path to output .pdf (default: same stem)")
    parser.add_argument("--keep-tex", type=Path, help="Optional path to save generated .tex for debugging")
    args = parser.parse_args()

    out_pdf = args.output_pdf or args.input_drawio.with_suffix(".pdf")
    tex_source = convert_drawio_to_tikz(args.input_drawio)
    if args.keep_tex:
        args.keep_tex.write_text(tex_source, encoding="utf-8")
    compile_tikz_to_pdf(tex_source, out_pdf)
    print(f"Exported crisp vector PDF: {out_pdf}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
