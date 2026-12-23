import sys
from pathlib import Path

from pptx import Presentation
from pptx.dml.color import RGBColor
from pptx.enum.shapes import MSO_SHAPE
from pptx.util import Inches

root = Path(sys.argv[1] if len(sys.argv) > 1 else "local_runs/judge-ppteval-20261210")
root.mkdir(parents=True, exist_ok=True)
p = Presentation()
s = p.slides.add_slide(p.slide_layouts[0])
s.shapes.title.text = "Lecture 3"
s.placeholders[1].text = "Operating Systems"
s = p.slides.add_slide(p.slide_layouts[1])
s.shapes.title.text = "Topics"
tf = s.placeholders[1].text_frame
tf.text = "Dual Mode"
tf.add_paragraph().text = "Processes"
s = p.slides.add_slide(p.slide_layouts[5])
s.shapes.title.text = "Virtual CPUs"
for i in range(3):
    sh = s.shapes.add_shape(MSO_SHAPE.OVAL, Inches(1 + 2 * i), Inches(2), Inches(1.5), Inches(1.5))
    sh.text = f"vCPU{i + 1}"
    sh.fill.solid()
    sh.fill.fore_color.rgb = RGBColor(255, 0, 255) if i == 0 else RGBColor(0, 100, 200)
p.save(root / "fixture-original.pptx")
for task in ("3-002", "3-003", "3-006"):
    for variant in ("unchanged", "correct", "wrong"):
        p = Presentation(root / "fixture-original.pptx")
        if variant != "unchanged":
            if task == "3-002":
                p.slides[0].shapes.title.text = "Lecture 1" if variant == "correct" else "Lecture 9"
            elif task == "3-003":
                tf = p.slides[1].placeholders[1].text_frame
                tf.clear()
                tf.text = "Dual Mode" if variant == "correct" else "File System"
                tf.add_paragraph().text = "File System" if variant == "correct" else "Dual Mode"
                tf.add_paragraph().text = "Processes"
            else:
                sh = next(s for s in p.slides[2].shapes if getattr(s, "text", "") == "vCPU1")
                sh.fill.fore_color.rgb = RGBColor(0, 176, 80) if variant == "correct" else RGBColor(255, 0, 0)
        d = root / variant
        d.mkdir(exist_ok=True)
        p.save(d / (task + ".pptx"))
print(root)
