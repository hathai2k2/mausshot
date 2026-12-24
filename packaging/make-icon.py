#!/usr/bin/env python3
"""Render mausshot.svg to PNG/ICO using PyQt5 QtSvg (+ Pillow for ICO)."""

import argparse
import os
import sys

from PyQt5.QtCore import Qt
from PyQt5.QtGui import QImage, QPainter
from PyQt5.QtSvg import QSvgRenderer
from PyQt5.QtWidgets import QApplication


def render_svg_to_png(svg_path: str, png_path: str, size: int) -> None:
    renderer = QSvgRenderer(svg_path)
    if not renderer.isValid():
        raise RuntimeError(f"Invalid SVG: {svg_path}")
    img = QImage(size, size, QImage.Format_ARGB32)
    img.fill(Qt.transparent)
    painter = QPainter(img)
    renderer.render(painter)
    painter.end()
    if not img.save(png_path, "PNG"):
        raise RuntimeError(f"Failed to save PNG: {png_path}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("svg", help="Input SVG path")
    parser.add_argument("--png", help="Output PNG path")
    parser.add_argument("--size", type=int, default=512, help="PNG size in px")
    parser.add_argument("--ico", help="Output Windows ICO path")
    args = parser.parse_args()

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    # Ensure Qt locates its bundled plugins even on PyQt5 5.15.12+ / headless CI runners
    if not os.environ.get("QT_QPA_PLATFORM_PLUGIN_PATH"):
        try:
            from PyQt5.QtCore import QLibraryInfo

            plugins_dir = QLibraryInfo.location(QLibraryInfo.PluginsPath)
            if not plugins_dir or not os.path.isdir(plugins_dir):
                import PyQt5

                qt_root = os.path.dirname(PyQt5.__file__)
                for cand in (
                    os.path.join(qt_root, "Qt5", "plugins"),
                    os.path.join(qt_root, "Qt", "plugins"),
                ):
                    if os.path.isdir(cand):
                        plugins_dir = cand
                        break
            if plugins_dir and os.path.isdir(plugins_dir):
                os.environ.setdefault("QT_PLUGIN_PATH", plugins_dir)
                plat_dir = os.path.join(plugins_dir, "platforms")
                if os.path.isdir(plat_dir):
                    os.environ["QT_QPA_PLATFORM_PLUGIN_PATH"] = plat_dir
        except Exception:
            pass
    _app = QApplication(sys.argv)

    if args.png:
        render_svg_to_png(args.svg, args.png, args.size)

    if args.ico:
        from PIL import Image

        tmp_png = args.png or (args.ico + ".tmp.png")
        if not args.png:
            render_svg_to_png(args.svg, tmp_png, 256)
        im = Image.open(tmp_png).convert("RGBA")
        im.save(
            args.ico,
            format="ICO",
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)],
        )
        if not args.png and os.path.exists(tmp_png):
            os.remove(tmp_png)


if __name__ == "__main__":
    main()
