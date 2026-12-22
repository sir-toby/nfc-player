"""Druckdateien (STL + STEP) für Gehäuse, Bodenplatte, Sockel und Testdrucke.

Alle STLs liegen schon in Druckausrichtung auf z = 0.
"""

from pathlib import Path

import model as m
from build123d import Align, Box, Cylinder, Pos, Rot, Text, export_step, export_stl, extrude

OUT = Path(__file__).parent / "print"
OUT.mkdir(parents=True, exist_ok=True)


def to_bed(shape, flip=False):
    """Auf das Druckbett legen; flip = Oberseite nach unten."""
    if flip:
        shape = Rot(180, 0, 0) * shape
    bb = shape.bounding_box()
    return Pos(-bb.center().X, -bb.center().Y, -bb.min.Z) * shape


def save(name, shape):
    export_stl(shape, str(OUT / f"{name}.stl"), tolerance=0.02, angular_tolerance=0.1)
    export_step(shape, str(OUT / f"{name}.step"))
    bb = shape.bounding_box()
    print(f"{name}: {bb.size.X:.1f} x {bb.size.Y:.1f} x {bb.size.Z:.1f} mm")


# --- Gesamtmodell ----------------------------------------------------------
save("gehaeuse", to_bed(m.shell, flip=True))  # Deckel nach unten drucken
save("bodenplatte", to_bed(m.bottom))
save("gewicht_deckel", to_bed(m.weight_cover, flip=True))  # Platte aufs Bett
save("sockel", to_bed(m.base, flip=True))  # Klebefläche aufs Bett, Tasche + Mulde oben
save("magnet_deckel", to_bed(m.mag_cover))  # Ø10,2 x 0,6, mehrere auf einmal drucken

# --- Test 1: Deckelstück mit Platinenhalter --------------------------------
# Ausschnitt aus dem echten Deckel: Rillen, Magnet-Dom, 4 Schraubdome, 2 Haltenasen.
cut = Pos(0, m.PCB_Y0 + m.PCB_L / 2, m.H - 15) * Box(m.PCB_W + 8, m.PCB_L + 1, 30)
test_lid = m.shell & cut
save("test1_deckel_platine", to_bed(test_lid, flip=True))

# --- Test 2: Button-Löcher ------------------------------------------------
# Runde 1 (28,6 / 29,0 / 29,4 in 3 mm) war zu klein: 29,4 nimmt den Knopf knapp auf,
# die Rastnasen gehen nicht durch. Runde 2: größere Löcher, einmal in 3 mm (Wand wie
# im Gehäuse) und einmal in 2 mm, falls die Rastnasen hinter 3 mm nicht greifen.
HOLES = (29.8, 30.2, 30.6, 31.0)


def hole_strip(thickness):
    n = len(HOLES)
    strip = Box(n * 40 + 6, 44, thickness)
    for i, d in enumerate(HOLES):
        x = (i - (n - 1) / 2) * 40
        strip -= Pos(x, 2, 0) * Cylinder(d / 2, thickness + 1)
        label = Text(f"{d:.1f}".replace(".", ","), font_size=5, align=(Align.CENTER, Align.CENTER))
        strip -= Pos(x, -18.5, thickness / 2 - 0.6) * extrude(label, amount=1)  # 0,6 tief
    return strip


save("test2_buttonloecher", to_bed(hole_strip(m.T)))
save("test2b_buttonloecher_2mm", to_bed(hole_strip(2.0)))
