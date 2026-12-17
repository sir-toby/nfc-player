# Enclosure

3D-printed box for the reader, the four buttons and the encoder, plus the figure base. Modelled in Python with [build123d](https://github.com/gumyr/build123d). Status: **test prints pending**, the full box is not printed yet.

![Outside](images/outside.png)

## Files

| Path | What |
|---|---|
| [`model.py`](model.py) | The parametric model. All dimensions live at the top. Also writes one STL per part to `out/` for the renders |
| [`export_print.py`](export_print.py) | Writes the print files (STL + STEP) to `print/`, already oriented for the bed |
| [`print/`](print/) | The print files, see [below](#print-files) |
| [`render/`](render/) | three.js page + Playwright script that renders the views in [`images/`](images/) |
| [`images/`](images/) | Renders of the current state |

Variant selection: `VARIANT=v1` (default) or `VARIANT=v2`, see [Variants](#variants).

```sh
python -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python export_print.py              # print/ for v1, plus base and test prints
VARIANT=v2 .venv/bin/python export_print.py   # print/*_v2
.venv/bin/python model.py                     # out/*.stl for the renders (VARIANT=v2 → out/v2/)
cd render && npm ci && cd ..
node render/shoot.js outside,xray,top,file:gehaeuse   # → out/*.png; DIR=v2 for variant 2
```

`shoot.js` needs `playwright-core` (or `PLAYWRIGHT_CORE=<path>`) and a Chromium (`CHROMIUM=<path>`, default `/usr/bin/chromium`). To look at all views in a browser, serve this folder (`python3 -m http.server`) and open `render/index.html?view=<name>`.

## Parts as measured

Measured by hand on the delivered parts, in mm.

**Reader ACR1552U:** taken out of its housing because the USB cable is soldered on directly. It goes in as a **bare PCB**.

- PCB 90 × 58, ~1.6 thick.
  - Components ~3 high on the back.
  - On the front (SIM socket side) only in the electronics part. The antenna area (~55 × 58, the end away from the solder joint) is flat.
- **Small holes, 3 per long side.** Measured from the edge with the solder joint: 13, 16 and 79.5.
  - **Screws:** the holes at 13 and 79.5, centre to centre **66.5 lengthwise × 52.5 across** (2.75 from the edge).
  - **Locating pegs:** the holes at 16 (Ø ~1). The original housing had small plastic pegs there.
- **Big holes:** Ø ~5, centre 6 from the short and 5 from the long edge. Unused.
- **Solder joint** at the short edge: **~10 stiff**, then 6 cm of flexible cable to the Y splitter.
- **Original screws:** self-tapping, Ø ~2, length ~4.5, head Ø ~3. Four are reused.
- **Ferrite sheet from the original housing:** 55 × 55, notched at the screw holes. It sits behind the antenna on the back of the PCB and ends at the level of the big holes. **Keep it:** it shields the antenna from the metal behind it.
- **Orientation as in the original housing:** SIM side up, facing the figures. The back lies on the ferrite.

**Zero Delay encoder:**
- Board **85 × 35**, ~20 high with the plugs.
- Holes ~3 from the corners, irregular.
- Cables: USB ~15 cm, to the buttons ~17 cm.

**Y splitter:** the hub is just a Y cable.
- Body **35 × 13 × 7**. The Pi end is tapered.
- Cable before the split: 4–5 thick.
- One branch is soldered to the reader, one goes to the encoder.

**Buttons, 30 mm arcade** (dealer drawing, roughly checked on the parts):

| Dimension | mm |
|---|---|
| Bezel, outer | Ø 32.8 |
| Plunger | Ø 24.7 |
| Body below the bezel | Ø 28.3 |
| Across the snap latches | Ø 29.7 |
| Across the side tabs | Ø 37.5 |
| Below the bezel, incl. panel | 22.0 |
| Above the panel | 7.9 |

**Tags:** NTAG215 stickers, Ø 25.

## Design

![Inside](images/xray.png)

| Topic | Decision |
|---|---|
| Size | **94 × 148 × 48** outside. Wall, lid and bottom plate 3. Vertical edges R10, top edges R4 |
| Material | PLA or PETG. No carbon- or metal-filled filament, it damps NFC |
| Reader | Lengthwise under the lid, antenna to the front, 3 air gap below the lid (for the SIM socket) |
| Reader mount | Screw bosses Ø5.5 from the lid. Pilot hole Ø1.6, 3.4 deep: 4.5 screw − 1.6 PCB + 0.5 spare, so the lid stays closed. Two pegs Ø1 in the 16 holes |
| Figure spot | **Flat** lid with an engraved cross (26 × 1.6, 0.4 deep), its centre over the antenna centre. 3 of lid above the antenna. A recess was tried first: with the lid face on the bed it cannot be printed (its floor hangs in the air) |
| Figures | Mixed. Big figures (foot > 25) get the sticker straight under the foot and are lined up on the cross. Small figures sit on a base |
| Figure base | **Ø30 × 3**. Underneath: recess Ø27 × 0.6 for the Ø25 sticker (1 mm play for glue, 1.5 rim). One magnet in the centre, sealed in during the print (0.6 skin on top, 0.6 floor below). The figure is glued on top |
| Magnets | **Ø10 × 1** discs, one kind only. **Centring instead of a recess:** one in the base centre, two stacked in the lid under the cross (act like one Ø10 × 2; glued in from below into a flat boss Ø14, `LID_MAG_SKIN` = 1 of lid above them). One pair only, so the base turns freely. 2.2 between the magnets |
| Magnet forces | Simulated with magpylib (N38, ±30 %). Held: **~250 g**. While placing, the base is pulled down ~50 g at 5 mm above the lid; it is pulled to the centre from ~8 mm off. For comparison Ø4 × 1.5 (1 / 2 stacked): 75 g, 5 g at 5 mm. Ø10 × 2 on both sides: 460 g, more than the box weighs, so the box would lift with the figure. A thicker `LID_MAG_SKIN` (1.5) brings it down to ~200 g. The plastic over the magnets carries this easily (~0.03 N/mm²) |
| NFC and magnets | Tested with Ø4: 4 magnets right on the antenna centre, tag still read from 2 cm. **Ø10 is more metal right on the sticker: test it** |
| Weight | Pocket on the bottom plate under the volume buttons, outside the antenna area: tray 64 × 38 outside, ~30 cm³ inside, closed by `gewicht_deckel` (glued). Steel washers or steel shot: ~150 g. Sand: only ~45 g. Box without weight: roughly 250–300 g (estimate) |
| Volume buttons | On top in front of the figure, hole centres 45 apart |
| Previous/next | In the side walls, level with the figure, below the PCB. Side tabs turned to front and back so they clear the PCB |
| Button holes | 29.0 in the model. To be checked with test print 2 |
| Encoder | Flat on the bottom plate, centred under the PCB. Four pads and a corner frame, fixed with adhesive pads (its holes are irregular, so no screws) |
| Opening | Bottom plate with 4× M3 countersunk screws (e.g. M3×8) in corner bosses |
| Feet | 4 shallow recesses (Ø13 × 1) under the bottom plate for adhesive bumpers Ø12. Against sliding when the side buttons are pressed |
| Cable exit | Slot 5.5 wide in the back wall, open at the bottom: lay the cable in, the bottom plate closes it |

**Clearances checked in the model:**
- Slot to corner boss: v1 2.75, v2 4.75.
- v1 post: 3 to the solder joint, 4 to the back wall.
- v2 channel: 2.1 to the corner boss, 1.4 to the encoder frame.

### Variants

Both are in `print/`, the test prints are the same for both.

- **v1** (`gehaeuse`, `bodenplatte`): the Y splitter lies loose. A post hangs from the lid, and a cable tie around it is the strain relief.
- **v2** (`gehaeuse_v2`, `bodenplatte_v2`):
  - The Y splitter stands on its edge in a channel on the bottom plate, right of the encoder, its Pi end towards the slot.
  - A stop at the back with a notch for the cable (open at the top) takes the pull on the cable. The tapered end seats in the notch.
  - A cable tie runs through one of two grooves under the splitter.
  - No post. The slot moves 2 towards the middle (x = 26).

![v2: bottom plate with encoder and Y splitter](images/boden_v2.png)

## Print files

All STLs are already oriented for the bed, no supports needed.

| File | What | Print |
|---|---|---|
| `test1_deckel_platine` | Lid section 66 × 91 with cross, magnet boss, 4 screw bosses, 2 pegs | first |
| `test2_buttonloecher` | Holes 28.6 / 29.0 / 29.4 in 3 wall, sizes engraved | first |
| `sockel` | Figure base Ø30 × 3 with a sealed magnet pocket | glue face down, **pause at 1.8** |
| `gewicht_deckel` | Cover for the weight pocket | plate down |
| `gehaeuse`, `gehaeuse_v2` | Walls + lid | lid face down |
| `bodenplatte`, `bodenplatte_v2` | Bottom plate with encoder frame, weight pocket, feet recesses | flat |

**Base with magnet:** printed top face down, the magnet pocket is closed on both sides.
1. In the slicer, add a pause (M600 / "pause print") **after the layer at 1.8 mm**, i.e. before the layer at 2.0 (0.2 layers).
2. At the pause, put one magnet in the pocket, **the right way up** (below), and resume. The next layers bridge over it.

**Magnet polarity.** All bases must be attracted by the lid, so they are set up against the lid:
1. Glue two magnets (stacked, they align themselves) into the boss under the lid. Their polarity does not matter.
2. Put a magnet on the cross on top of the lid; it snaps into the attracting position. Stack more magnets on top of it; each takes the same orientation.
3. For each base, take the top magnet off the stack **without turning it** and put it into the pocket with the face that pointed **down** (towards the lid) now facing **up**. The base is printed upside down, so in use that face points down again.

The magnets are a swallowing hazard for children: only ever sealed in a printed base or behind the lid, never glued into an open pocket.

When printing the box:
- The side button holes are horizontal circles, so their top may sag a little.
- The R4 edge lies right at the bed.
- For the pegs (Ø1), 0.12–0.16 layers print cleaner. If they break off, the four screws hold the PCB anyway.

## Test plan

**Test 1, reader:**
1. Ferrite sheet on the back of the PCB, PCB screwed to the bosses with the 4 original screws.
   - Do the screws bite without cracking the boss? If not, change the pilot hole Ø1.6.
2. Magnets into the lid boss, reader on the Pi, a base with a sticker and magnet on the cross.
   - It must be read, centred and slightly off-centre.
   - Is it still read with the Ø10 magnets? Does the base snap to the centre, without lifting the test piece when pulled off?
   - Too strong: `LID_MAG_SKIN` up (1.5). Too weak: a third magnet under the lid stack (2 of room to the PCB).
   - Lifted, playback stops after the debounce.
3. A sticker straight on the lid, as under a big figure.
4. Optional: a steel washer at the front next to the test piece, for a possible weight pocket.

Done so far: the first test 1 (with the recess) showed the recess cannot be printed; Ø4 magnets on the antenna do not hurt reading.

**Test 2, buttons:** which hole holds a button firmly, with the latches catching behind the edge?

Feed the results back into `model.py`: `SCREW_PILOT`, `HOLE_BTN`, `LID_MAG_SKIN`.

## Open

- **Results** of the new test 1 (screws, centring with the magnets) and test 2.
- **v1 or v2** for the Y splitter.
- **Weight:** steel in the pocket is ~30 mm below and in front of the antenna, behind the ferrite; check reading once with washers next to the test piece.
- The bumper diameter, if the bumpers bought differ from Ø12.
