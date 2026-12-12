"""Apply visual-only MDO Fluid resources to the existing signed Android project."""
from pathlib import Path
import xml.etree.ElementTree as ET

root = Path("app/src/main")
colors = root / "res/values/colors.xml"
tree = ET.parse(colors)
palette = {
    "bg": "#171321", "card": "#252035", "track": "#362D4A",
    "orange": "#BCA5F5", "green": "#2ED573", "grey": "#C3BBD2",
    "white": "#F5F1FC",
}
for element in tree.getroot().findall("color"):
    name = element.attrib.get("name")
    if name in palette:
        element.text = palette.pop(name)
assert not palette, f"Unexpected Android color resources: {palette}"
tree.write(colors, encoding="utf-8", xml_declaration=True)

for filename, radius in (("bg_card.xml", "22dp"), ("bg_btn_secondary.xml", "20dp"), ("bg_btn_primary.xml", "20dp")):
    path = root / "res/drawable" / filename
    ns = "http://schemas.android.com/apk/res/android"
    ET.register_namespace("android", ns)
    t = ET.parse(path)
    shape = t.getroot()
    shape.find("corners").set("{" + ns + "}radius", radius)
    if filename != "bg_btn_primary.xml":
        border = ET.SubElement(shape, "stroke")
        border.set("{" + ns + "}width", "1dp")
        border.set("{" + ns + "}color", "#40364F")
    t.write(path, encoding="utf-8", xml_declaration=True)

# The Activity also colors status text programmatically. Keep these roles consistent.
path = root / "java/com/mdovideo/silent/MainActivity.kt"
source = path.read_text(encoding="utf-8")
for old, new in (("#6B7690", "#C3BBD2"), ("#FF9F43", "#BCA5F5")):
    assert old in source, f"Unexpected status color: {old}"
    source = source.replace(old, new)
path.write_text(source, encoding="utf-8")
print("MDO Fluid applied to Android resources and status colors")
