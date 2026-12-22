"""NFC-Player-Gehäuse, Konzeptmodell (build123d).

Koordinaten in mm: X = Breite (links/rechts), Y = Tiefe (0 = Vorderkante),
Z = Höhe (0 = Unterkante). Exportiert jedes Teil als STL nach out/
(nur für die Renderbilder; Druckdateien macht export_print.py).
"""

from pathlib import Path

from build123d import (
    Axis,
    Box,
    Cylinder,
    Location,
    Plane,
    Pos,
    Rot,
    Solid,
    Sphere,
    Vector,
    export_stl,
    fillet,
)

OUT = Path(__file__).parent / "out"
OUT.mkdir(parents=True, exist_ok=True)

# --- Hauptmaße ---------------------------------------------------------------
W, D, H = 94.0, 148.0, 48.0
T = 3.0  # Wand, Deckel, Boden
R_CORNER = 10.0  # senkrechte Kanten
R_TOP = 4.0  # obere Kanten
# Figurenplatz: Deckel oben flach (eine Mulde lässt sich mit der Oberseite auf dem
# Bett nicht drucken). Markiert mit konzentrischen Rillen, nur eine Schicht tief: matt
# gegen die glatte erste Schicht. Zentriert wird mit Magneten.
RINGS_D, RING_W, RING_PITCH, RING_DEPTH = 30.0, 0.8, 1.6, 0.2
# Magnete Ø10 x 1. Deckel: 2 gestapelt (wirkt wie Ø10 x 2), von unten in einen flachen
# Dom geklebt, LID_MAG_SKIN Deckel darüber. Haltekraft simuliert (magpylib, N38) ~250 g
# bei 1 mm; mehr Haut = weniger Kraft (1,5 mm ~200 g).
MAG_D, MAG_H = 10.0, 1.0
LID_MAG_N, LID_MAG_SKIN, LID_MAG_BOSS_D = 2, 1.0, 14.0
LID_MAG_POCKET = (MAG_D + 0.2, LID_MAG_N * MAG_H + 0.1)
# Figurensockel: Sticker Ø25 in Mulde Ø27 (Kleber-Toleranz), Rand 1,5. Magnettasche von
# oben offen (der Drucker kann schlecht pausieren): Magnet rein, mit Heißkleber oder dem
# Magnetdeckel verschließen, Figur darüber kleben. Der Magnet wird zum Deckel hin gezogen,
# also auf den gedruckten Boden, nicht gegen den Verschluss.
# Schichten von unten: 0,6 Sticker-Mulde | 0,6 Boden | Tasche (Magnet + Deckel + Luft).
BASE_D, BASE_H = 30.0, 3.0
STICKER_D, STICKER_DEPTH = 27.0, 0.6
BASE_MAG_FLOOR = 0.6
MAG_COVER = (MAG_D + 0.2, 0.6)  # eigener kleiner Deckel für die Tasche
BASE_MAG_POCKET = (MAG_D + 0.4, BASE_H - STICKER_DEPTH - BASE_MAG_FLOOR)  # bis oben offen
Z_LID = H - T  # Unterseite Deckel

# Leser-Platine: längs, Antenne vorne
PCB_L, PCB_W, PCB_T = 90.0, 58.0, 1.6
PCB_Y0 = T + 40.0  # Vorderkante Platine (davor der Lautstärke-Streifen)
PCB_GAP = 3.0  # Luft unter dem Deckel (SIM-Sockel)
PCB_Z = Z_LID - PCB_GAP - PCB_T
ANT_L = 55.0
FIG_Y = PCB_Y0 + ANT_L / 2  # Figurenmitte = Antennenmitte
HOLE_D = 5.0  # große Löcher (ungenutzt)
HOLES = [(sx * (PCB_W / 2 - 5), PCB_Y0 + dy) for sx in (-1, 1) for dy in (6, PCB_L - 6)]
# Kleine Löcher, je 3 pro Seite. Schrauben (wie im Original) Mitte-Mitte, nach Testdruck 1
# korrigiert (gemessen war 66,5 x 52,5): 66 längs, 53 quer, längs um die alte Mitte
# (13,25 und 79,25 von der Lötkante). 16 = Haltenase gegen Verrutschen.
SCREW_PITCH_L, SCREW_PITCH_W = 66.0, 53.0
SCREW_EDGE = 13.25  # vordere Schraube: Abstand von der Lötkante
SCREW_D, SCREW_L, SCREW_HEAD = 2.0, 4.5, 3.0  # Blechschraube aus dem Originalgehäuse
SCREW_HOLE_D = 2.0  # Loch in der Platine (Darstellung)
SCREW_PILOT = 1.8  # Kernloch im Dom (1,6 war nach dem Druck zu eng)
SCREW_HOLES = [
    (sx * SCREW_PITCH_W / 2, PCB_Y0 + PCB_L - d)
    for sx in (-1, 1)
    for d in (SCREW_EDGE, SCREW_EDGE + SCREW_PITCH_L)
]
PEG_D = 1.0
PEG_HOLES = [(sx * SCREW_PITCH_W / 2, PCB_Y0 + PCB_L - 16) for sx in (-1, 1)]
FERRITE = (
    55.0,
    55.0,
    0.3,
)  # Ferritfolie aus dem Originalgehäuse, hinter der Antenne, Aussparungen an den Schrauben

# Arcade-Button (Händlermaße)
BEZEL_D, BEZEL_T = 32.8, 3.5
PLUNGER_D, ABOVE = 24.7, 7.9
BODY_D, BODY_DEPTH, CONTACT = 28.3, 19.0, 3.0  # unter der Platte: Körper, dann Fahnen
HOLE_BTN = 30.2  # Testdruck 2, Runde 2: 30,2 in 2 mm Wand
BTN_WALL = 2.0  # Wand rund um die Button-Löcher, innen ausgespart (3 war zu dick)
BTN_THIN_D = 40.0  # Durchmesser der Aussparung (seitliche Laschen Ø37,5)

VOL_Y = T + 20.0
VOL_X = 22.5
SIDE_Z = 21.4

ENC_L, ENC_W, ENC_H = 85.0, 35.0, 20.0
ENC_Z = T + 3.0


def seg(p1, p2, r):
    """Zylinder von p1 nach p2."""
    a, b = Vector(*p1), Vector(*p2)
    return Solid.make_cylinder(r, (b - a).length, Plane(origin=a, z_dir=b - a))


def button(axis_plane: Plane):
    """Button, Plattenoberseite in axis_plane, z_dir zeigt nach außen."""
    parts = [
        Solid.make_cylinder(BEZEL_D / 2, BEZEL_T, axis_plane),
        Solid.make_cylinder(PLUNGER_D / 2, ABOVE, axis_plane),
        Solid.make_cylinder(BODY_D / 2, BODY_DEPTH + T, axis_plane.offset(-(BODY_DEPTH + T))),
    ]
    contacts = [
        Box(2.8, 0.8, CONTACT).locate(
            axis_plane.location * Location((sx * 6.45, 0, -(BODY_DEPTH + T) - CONTACT / 2))
        )
        for sx in (-1, 1)
    ]
    return parts, contacts


# --- Gehäuse (Wände + Deckel), Boden separat verschraubt --------------------
def rounded_box(w, d, h, r_vert, r_top=0.0):
    b = Box(w, d, h)
    b = fillet(b.edges().filter_by(Axis.Z), r_vert)
    if r_top:
        b = fillet(b.edges().group_by(Axis.Z)[-1], r_top)
    return b


shell = Pos(0, D / 2, H / 2) * rounded_box(W, D, H, R_CORNER, R_TOP)
shell -= Pos(0, D / 2, (H - T) / 2) * rounded_box(W - 2 * T, D - 2 * T, H - T, R_CORNER - T)
# Rillen-Textur als Positionshilfe, Mitte = Antennenmitte (außen beginnend)
r_out = RINGS_D / 2
while r_out > RING_W:
    ring = Cylinder(r_out, RING_DEPTH + 0.01) - Cylinder(r_out - RING_W, RING_DEPTH + 0.02)
    shell -= Pos(0, FIG_Y, H - RING_DEPTH / 2) * ring
    r_out -= RING_PITCH
# Magnet-Dom unter dem Figurenplatz, Tasche von unten offen
lid_mag_top = H - LID_MAG_SKIN
lid_mag_bottom = lid_mag_top - LID_MAG_POCKET[1]
lid_boss_bottom = min(lid_mag_bottom, Z_LID) - 0.9  # Wand rund um die Tasche zum Kleben
shell += Pos(0, FIG_Y, (lid_boss_bottom + Z_LID) / 2) * Cylinder(
    LID_MAG_BOSS_D / 2, Z_LID - lid_boss_bottom
)
shell -= Pos(0, FIG_Y, (lid_boss_bottom + lid_mag_top) / 2 - 0.05) * Cylinder(
    LID_MAG_POCKET[0] / 2, lid_mag_top - lid_boss_bottom + 0.1
)
# Lautstärke-Löcher, Deckel innen rundherum auf BTN_WALL ausgedünnt
thin = T - BTN_WALL
for sx in (-1, 1):
    shell -= Pos(sx * VOL_X, VOL_Y, H - T / 2) * Cylinder(HOLE_BTN / 2, T + 1)
    shell -= Pos(sx * VOL_X, VOL_Y, Z_LID + thin / 2 - 0.01) * Cylinder(BTN_THIN_D / 2, thin + 0.02)
# Seiten-Löcher, Wand innen rundherum auf BTN_WALL ausgedünnt
for sx in (-1, 1):
    shell -= (
        Pos(sx * (W / 2 - T / 2), FIG_Y, SIDE_Z) * Rot(0, 90, 0) * Cylinder(HOLE_BTN / 2, T + 1)
    )
    shell -= (
        Pos(sx * (W / 2 - T + thin / 2 - 0.01), FIG_Y, SIDE_Z)
        * Rot(0, 90, 0)
        * Cylinder(BTN_THIN_D / 2, thin + 0.02)
    )
# Schraubdome für die Platine (vom Deckel herab). Kernloch so tief, wie die
# Schraube nach der Platine noch reicht, plus 0,5 mm Luft.
PILOT_DEPTH = SCREW_L - PCB_T + 0.5
for x, y in SCREW_HOLES:
    shell += Pos(x, y, PCB_Z + PCB_T + PCB_GAP / 2) * Cylinder(2.75, PCB_GAP)
    shell -= Pos(x, y, PCB_Z + PCB_T + PILOT_DEPTH / 2) * Cylinder(SCREW_PILOT / 2, PILOT_DEPTH)
# Haltenasen: Dom bis zur Platine, Stift durch das 16-mm-Loch
for x, y in PEG_HOLES:
    shell += Pos(x, y, PCB_Z + PCB_T + PCB_GAP / 2) * Cylinder(2, PCB_GAP)
    shell += Pos(x, y, PCB_Z + PCB_T / 2 - 0.3) * Cylinder(PEG_D / 2, PCB_T + 0.6)
# Schraubdome in den Ecken für die Bodenplatte
for sx in (-1, 1):
    for y in (T + 6, D - T - 6):
        shell += Pos(sx * (W / 2 - T - 6), y, (Z_LID + T) / 2) * Cylinder(4.5, Z_LID - T)
        shell -= Pos(sx * (W / 2 - T - 6), y, (Z_LID + T) / 2 - 1) * Cylinder(1.25, Z_LID - T)
# Kabelauslass hinten rechts, vor ihm die Rinne für das Y-Stück (Bodenplatte)
SLOT_X = 26.0  # Luft zum Eck-Dom
# Kabelschlitz von unten offen (Kabel einlegen, Bodenplatte schließt ihn)
CABLE_D = 5.5
shell -= Pos(SLOT_X, D - T / 2, 14 / 2) * Box(CABLE_D, T + 1, 14)
shell -= Pos(SLOT_X, D - T / 2, 14) * Rot(90, 0, 0) * Cylinder(CABLE_D / 2, T + 1)

# Bodenplatte (liegt zwischen den Wänden auf den Domen)
bottom = Pos(0, D / 2, T / 2) * rounded_box(W - 2 * T - 0.4, D - 2 * T - 0.4, T, R_CORNER - T - 0.2)
for sx in (-1, 1):
    for y in (T + 6, D - T - 6):
        bottom -= Pos(sx * (W / 2 - T - 6), y, T / 2) * Cylinder(1.7, T + 1)
        # Senkung für M3-Senkkopf (Ø6, 90°)
        bottom -= Pos(sx * (W / 2 - T - 6), y, 0) * Solid.make_cone(3.2, 0, 3.2)
# Encoder: Auflagepads (für Klebepads) und ein Rahmen, der ihn in Position hält.
# Seine Löcher sitzen unregelmäßig, deshalb keine Schrauben.
ENC_Y = PCB_Y0 + PCB_L / 2
for sx in (-1, 1):
    for sy in (-1, 1):
        bottom += Pos(sx * (ENC_W / 2 - 4), ENC_Y + sy * (ENC_L / 2 - 4), T + 1.5) * Box(7, 7, 3)
frame_in = Box(ENC_W + 1, ENC_L + 1, 5.2)
frame = Box(ENC_W + 1 + 2.4, ENC_L + 1 + 2.4, 5.2) - frame_in
frame -= Box(ENC_W - 8, ENC_L + 10, 6) + Box(ENC_W + 10, ENC_L - 20, 6)  # nur Ecken stehen lassen
bottom += Pos(0, ENC_Y, T + 2.6) * frame

# Klebefüße: flache Mulden unten (für Puffer Ø12)
FOOT_D, FOOT_DEPTH = 13.0, 1.0
FEET = [(sx * 33, y) for sx in (-1, 1) for y in (22, D - 22)]
for x, y in FEET:
    bottom -= Pos(x, y, FOOT_DEPTH / 2) * Cylinder(FOOT_D / 2, FOOT_DEPTH + 0.01)

# Gewichtstasche vorne unter den Lautstärke-Buttons (außerhalb der Antennenfläche):
# offene Wanne auf der Bodenplatte, Deckel als eigenes Teil (einkleben).
# Platz: Eck-Dome ab x = 33,5; Buttons mit Kontakten bis z = 23.
WEIGHT_X, WEIGHT_Y0, WEIGHT_Y1, WEIGHT_TOP = 32.0, T + 1.0, PCB_Y0 - 1.0, 19.0
WEIGHT_WALL, WEIGHT_COVER_T = 1.6, 1.6
w_len = WEIGHT_Y1 - WEIGHT_Y0
w_mid = (WEIGHT_Y0 + WEIGHT_Y1) / 2
tray = Pos(0, w_mid, (T + WEIGHT_TOP) / 2) * Box(2 * WEIGHT_X, w_len, WEIGHT_TOP - T)
tray -= Pos(0, w_mid, (T + WEIGHT_TOP) / 2 + 0.01) * Box(
    2 * WEIGHT_X - 2 * WEIGHT_WALL, w_len - 2 * WEIGHT_WALL, WEIGHT_TOP - T
)
bottom += tray
# Deckel: Platte auf den Wänden, Steg 2 mm tief in die Wanne (0,3 Spiel)
w_in = (2 * WEIGHT_X - 2 * WEIGHT_WALL - 0.6, w_len - 2 * WEIGHT_WALL - 0.6)
weight_cover = Pos(0, w_mid, WEIGHT_TOP + WEIGHT_COVER_T / 2) * Box(
    2 * WEIGHT_X, w_len, WEIGHT_COVER_T
)
weight_cover += Pos(0, w_mid, WEIGHT_TOP - 1) * (
    Box(w_in[0], w_in[1], 2) - Box(w_in[0] - 2.4, w_in[1] - 2.4, 2.1)
)
WEIGHT_VOLUME = (2 * WEIGHT_X - 2 * WEIGHT_WALL) * (w_len - 2 * WEIGHT_WALL) * (WEIGHT_TOP - T - 2)
weight = Pos(0, w_mid, T + (WEIGHT_TOP - T - 2) / 2) * Box(
    2 * WEIGHT_X - 2 * WEIGHT_WALL - 1, w_len - 2 * WEIGHT_WALL - 1, WEIGHT_TOP - T - 2
)

# Rinne für das Y-Stück (35 x 13 x 7), hochkant, Kabelende zum Schlitz.
# Ein Anschlag hinten nimmt den Zug am Pi-Kabel auf, ein Kabelbinder hält es fest.
YP_L, YP_H, YP_W = 35.0, 13.0, 7.0
YP_Y1 = D - T - 9  # hinteres Ende (Kabelabgang), davor Platz für die Tülle
YP_Y0 = YP_Y1 - YP_L
YP_Z0 = T
TIE_Y = (YP_Y0 + 5, YP_Y0 + 15)  # Abstand zu den Fuß-Mulden
ch_in, wall, ch_h = YP_W + 0.6, 1.6, 10.0
y_in0, y_in1 = YP_Y0 - 1, YP_Y1 + 1  # Innenraum, 1 mm Spiel an beiden Enden
y_out1 = y_in1 + wall  # Rückseite des Anschlags
rinne = Pos(SLOT_X, (y_in0 + y_out1) / 2, T + ch_h / 2) * Box(
    ch_in + 2 * wall, y_out1 - y_in0, ch_h
)
rinne -= Pos(SLOT_X, (y_in0 - 1 + y_in1) / 2, T + ch_h / 2 + 0.01) * Box(
    ch_in, y_in1 - y_in0 + 1, ch_h
)  # vorne offen
# Kerbe für das Kabel durch den Anschlag, von 1 mm über dem Boden bis oben offen
rinne -= Pos(SLOT_X, (y_in1 + y_out1) / 2, T + 1 + ch_h / 2) * Box(CABLE_D, wall + 2, ch_h)
bottom += rinne
for y in TIE_Y:  # Kabelbinder: Nut unter dem Y-Stück, Durchlass in den Wänden
    bottom -= Pos(SLOT_X, y, T) * Box(ch_in + 2 * wall + 1, 4, 3)

# --- Leser-Platine ---------------------------------------------------------
pcb = Pos(0, PCB_Y0 + PCB_L / 2, PCB_Z + PCB_T / 2) * Box(PCB_W, PCB_L, PCB_T)
for x, y in HOLES:
    pcb -= Pos(x, y, PCB_Z + PCB_T / 2) * Cylinder(HOLE_D / 2, PCB_T + 1)
for x, y in SCREW_HOLES:
    pcb -= Pos(x, y, PCB_Z + PCB_T / 2) * Cylinder(SCREW_HOLE_D / 2, PCB_T + 1)
for x, y in PEG_HOLES:
    pcb -= Pos(x, y, PCB_Z + PCB_T / 2) * Cylinder(PEG_D / 2 + 0.1, PCB_T + 1)
screws = [Pos(x, y, PCB_Z - 0.6) * Cylinder(SCREW_HEAD / 2, 1.2) for x, y in SCREW_HOLES]
ferrite = Pos(0, PCB_Y0 + 6 + FERRITE[1] / 2, PCB_Z - FERRITE[2] / 2) * Box(*FERRITE)
for x, y in SCREW_HOLES:
    ferrite -= Pos(x, y, PCB_Z - FERRITE[2] / 2) * Cylinder(SCREW_HEAD / 2 + 1, 1)
pcb_parts = [
    # Elektronik-Ende: SIM-Sockel oben, Bauteile unten
    Pos(0, PCB_Y0 + ANT_L + 17, PCB_Z + PCB_T + 1.25) * Box(28, 26, 2.5),
    Pos(0, PCB_Y0 + ANT_L + 17, PCB_Z - 1.5) * Box(44, 28, 3),
]
antenna = Pos(0, PCB_Y0 + ANT_L / 2, PCB_Z + PCB_T + 0.05) * Box(PCB_W - 4, ANT_L - 4, 0.1)
antenna -= Pos(0, PCB_Y0 + ANT_L / 2, PCB_Z + PCB_T + 0.05) * Box(PCB_W - 8, ANT_L - 8, 0.2)
solder = Pos(8, PCB_Y0 + PCB_L + 5, PCB_Z + PCB_T / 2) * Box(8, 10, 5)

# --- Encoder ---------------------------------------------------------------
encoder = Pos(0, ENC_Y, ENC_Z + 0.8) * Box(ENC_W, ENC_L, 1.6)
enc_plugs = [
    Pos(sx * (ENC_W / 2 - 4), ENC_Y + dy, ENC_Z + 1.6 + 4) * Box(7, 6, 8)
    for sx in (-1, 1)
    for dy in range(-36, 40, 9)
]

# --- Buttons ---------------------------------------------------------------
btn_parts, btn_contacts = [], []
for sx in (-1, 1):
    p, c = button(Plane(origin=(sx * VOL_X, VOL_Y, H), z_dir=(0, 0, 1)))
    btn_parts += p
    btn_contacts += c
    p, c = button(Plane(origin=(sx * W / 2, FIG_Y, SIDE_Z), z_dir=(sx, 0, 0)))
    btn_parts += p
    btn_contacts += c

# --- Kabel -----------------------------------------------------------------
s0 = (8, PCB_Y0 + PCB_L + 10, PCB_Z + 1)
zc = YP_Z0 + YP_H / 2
front = (SLOT_X, YP_Y0 - 3, zc)
cables = [
    Pos(SLOT_X, (YP_Y0 + YP_Y1) / 2, zc) * Box(YP_W, YP_L, YP_H),  # Y-Stück
    seg(s0, (14, D - T - 4, 34), 2),
    seg((14, D - T - 4, 34), (18, YP_Y0 - 10, 20), 2),
    seg((18, YP_Y0 - 10, 20), front, 2),  # zum Leser
    seg(front, (12, ENC_Y + ENC_L / 2 + 4, 12), 1.8),  # zum Encoder
    seg((12, ENC_Y + ENC_L / 2 + 4, 12), (6, ENC_Y + ENC_L / 2 - 4, ENC_Z + 4), 1.8),
    seg((SLOT_X, YP_Y1, zc), (SLOT_X, D - T - 2, 11), 2.5),
    seg((SLOT_X, D - T - 2, 11), (SLOT_X, D + 25, 11), 2.5),  # zum Pi
]
tie = Pos(SLOT_X, TIE_Y[1], zc) * Box(YP_W + 3, 2.5, YP_H + 3) - Pos(SLOT_X, TIE_Y[1], zc) * Box(
    YP_W + 1, 3, YP_H + 1
)

# --- Figur auf Sockel ------------------------------------------------------
base_z = H
base = Pos(0, FIG_Y, base_z + BASE_H / 2) * Cylinder(BASE_D / 2, BASE_H)
base -= Pos(0, FIG_Y, base_z + STICKER_DEPTH / 2) * Cylinder(STICKER_D / 2, STICKER_DEPTH + 0.01)
base_mag_z = base_z + STICKER_DEPTH + BASE_MAG_FLOOR
base -= Pos(0, FIG_Y, base_mag_z + BASE_MAG_POCKET[1] / 2 + 0.01) * Cylinder(
    BASE_MAG_POCKET[0] / 2, BASE_MAG_POCKET[1] + 0.02
)
assert BASE_MAG_POCKET[1] >= MAG_H + MAG_COVER[1]  # Magnet + Deckel passen hinein
mag_cover = Pos(0, FIG_Y, base_mag_z + MAG_H + MAG_COVER[1] / 2) * Cylinder(
    MAG_COVER[0] / 2, MAG_COVER[1]
)
magnets = [
    Pos(0, FIG_Y, base_mag_z + MAG_H / 2) * Cylinder(MAG_D / 2, MAG_H),
    Pos(0, FIG_Y, lid_mag_top - LID_MAG_N * MAG_H / 2) * Cylinder(MAG_D / 2, LID_MAG_N * MAG_H),
]
sticker = Pos(0, FIG_Y, base_z + 0.15) * Cylinder(12.5, 0.3)
figure = [
    Pos(0, FIG_Y, base_z + BASE_H + 11) * Cylinder(8, 22),
    Pos(0, FIG_Y, base_z + BASE_H + 22 + 7) * Sphere(8),
]

parts = {
    "shell": shell,
    "bottom": bottom,
    "pcb": pcb,
    "pcb_parts": pcb_parts,
    "antenna": antenna,
    "solder": solder,
    "screws": screws,
    "ferrite": ferrite,
    "encoder": encoder,
    "enc_plugs": enc_plugs,
    "buttons": btn_parts,
    "contacts": btn_contacts,
    "cables": cables + [tie],
    "base": base,
    "sticker": sticker,
    "magnets": magnets,
    "weight_cover": weight_cover,
    "weight": weight,
    "figure": figure,
}

for name, obj in parts.items():
    if isinstance(obj, list):
        obj = obj[0].fuse(*obj[1:]) if len(obj) > 1 else obj[0]
    export_stl(obj, str(OUT / f"{name}.stl"), tolerance=0.05, angular_tolerance=0.2)
    print(name, "ok")
